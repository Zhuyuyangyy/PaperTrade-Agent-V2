"""A01 阶段二：下载 150+ symbol 的日线（2023-01 → 2026-11）并统计覆盖率。

## 三个关键工程决定（都是被实测逼出来的）

1. **不把 2026-11 交给 `monthly_daily`**
   2026-11 的月度包要到 12 月中旬才发布，现在请求是硬 404。
   `_fetch_zip` 对 404 也会重试 4 次（0.6+1.2+2.4+4.8 ≈ 9s），
   170 个 symbol 就是 25 分钟纯等待——比真正下载还慢。
   所以只把「listing 确认存在」的月份传进去，2026-11 单独走逐日补齐。

2. **清单（manifest）必须缓冲后批量落盘**
   `data.py._record_manifest` 是「读整个 JSON → 改一个键 → 写整个 JSON」。
   本轮要写约 1.2 万个文件，manifest 会长到 ~400KB，
   逐次重写就是 O(n²) ≈ 5GB 的无谓 IO（还要争锁）。
   这里在**本进程内**替换成内存字典，每 1000 条合并落盘一次。
   只影响本次运行的速度，落盘格式与 `data.py` 完全一致。

3. **symbol 的月份必须来自 listing，不能来自「起止月推连续」**
   实测 1075 个 symbol 里只有 2 个（`*SETTLED`）月份不连续，
   但只要有洞就会 404 重试；用 listing 的精确月份表可以做到零 404。

## 幂等性

文件存在即跳过（`_fetch_zip` 的行为），所以**中断后直接重跑**，
已下载的不重复下。coverage 每次从头重算，不做增量——统计必须可复现。
"""

from __future__ import annotations

import json
import re
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import data as D  # noqa: E402

OUT = D.HERE / "_out"
OUT.mkdir(parents=True, exist_ok=True)
ENGINE = D.CACHE / "engine_daily"

WINDOW_START = "2023-01"
WINDOW_END = "2026-11"
LAST_MONTHLY = "2026-10"          # 2026-11 只有日线

N_LIVE_LARGE = 110                # 存续、加密、按成交额前 110
N_DELISTED = 45                   # 已退市（含 2023 年后退市），对抗幸存者偏差
N_EQUITY = 15                     # 代币化股票/商品，单独标记，供对照

# 2026 年 Binance UM 上出现了大量「代币化股票/ETF/商品」永续，
# 它们和有基本面锚的现货联动，与加密横截面的机制完全不同。
# 混进 H9-01/H9-02 的横截面会直接污染分层。
# 这里的名单是**按 ticker 常识人工判别**的，不是官方分类——报告里须声明这一点。
EQUITY_LIKE = {
    "SOXL", "SOXS", "NVDA", "TSLA", "GOOGL", "INTC", "MSTR", "QQQ", "SPY",
    "TQQQ", "AAPL", "AMD", "META", "MRVL", "NBIS", "COIN", "AAOI", "EWY",
    "DRAM", "SNDK", "SKHYNIX", "SKHY", "KORU", "SPCX", "MU", "MUU",
    "SAMSUNG", "CRCL", "LITE", "US", "BR", "MVLL", "UNITREE", "MET",
    "XAU", "XAG", "XAUT", "PAXG", "CL", "BZ", "NATGAS", "COPPER", "PLTR",
    "ORCL", "AMZN", "MSFT", "NFLX", "BABA", "HOOD", "SQ", "SHOP", "ARM",
}

_MANIFEST_BUF: dict[str, dict] = {}
_MANIFEST_FLUSH_EVERY = 1000


def _install_manifest_buffer() -> None:
    """把 data.py 的逐条落盘替换成缓冲落盘（仅本进程生效）。"""
    real_record = D._record_manifest
    counter = {"n": 0}

    def buffered(key: str, sha: str, size: int) -> None:
        _MANIFEST_BUF[key] = {"sha256": sha, "bytes": size}
        counter["n"] += 1
        if counter["n"] % _MANIFEST_FLUSH_EVERY == 0:
            _flush_manifest(real_record)

    D._record_manifest = buffered
    D._real_record = real_record


def _flush_manifest(real_record=None) -> None:
    real_record = real_record or getattr(D, "_real_record", None)
    if not real_record or not _MANIFEST_BUF:
        return
    m = {}
    if D.MANIFEST.is_file():
        try:
            m = json.loads(D.MANIFEST.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            m = {}
    m.update(_MANIFEST_BUF)
    D._atomic_write(D.MANIFEST,
                    json.dumps(m, ensure_ascii=False, indent=0).encode())
    _MANIFEST_BUF.clear()


# ---------------------------------------------------------------------------
# 资产池选择
# ---------------------------------------------------------------------------

def base_ticker(symbol: str) -> str:
    """BTCUSDT -> BTC；1000PEPEUSDT -> 1000PEPE。只用于资产类别判别。"""
    for suf in ("USDT", "USDC", "BUSD", "USD"):
        if symbol.endswith(suf):
            return symbol[: -len(suf)]
    return symbol


def classify(symbol: str) -> str:
    t = base_ticker(symbol)
    # 1000X / 1000000X 是 Binance 的面值压缩命名，本质仍是加密资产
    core = re.sub(r"^(1000000|1000)", "", t)
    return "equity" if core in EQUITY_LIKE else "crypto"


def span_months(a: str, b: str) -> int:
    y0, m0 = map(int, a.split("-"))
    y1, m1 = map(int, b.split("-"))
    return (y1 - y0) * 12 + (m1 - m0) + 1


def build_selection(univ: dict) -> list[dict]:
    recs = univ["records"]
    # 交割合约（BTCUSDT_230331 这类带日期后缀）不是永续，剔除
    recs = [r for r in recs if not re.search(r"_\d{6}$", r["symbol"])]
    # ...SETTLED 是结算残留键，不是真实可交易 symbol
    recs = [r for r in recs if not r["symbol"].endswith("SETTLED")]

    for r in recs:
        r["asset_class"] = classify(r["symbol"])

    crypto = [r for r in recs if r["asset_class"] == "crypto"]
    equity = [r for r in recs if r["asset_class"] == "equity"]

    live_crypto = [r for r in crypto if not r["delisted"]]
    # USDC 计价与 USDT 计价是同一标的的两套保证金，进同一横截面会重复计数
    live_usdt = [r for r in live_crypto if r["quoted"] == "USDT"]

    picked: list[dict] = []
    seen = set()

    def take(pool, n, why):
        k = 0
        for r in pool:
            if k >= n:
                break
            if r["symbol"] in seen:
                continue
            seen.add(r["symbol"])
            rr = dict(r)
            rr["pick_reason"] = why
            picked.append(rr)
            k += 1
        return k

    take(live_usdt, N_LIVE_LARGE, "live_crypto_top_qv")

    # 退市标的：必须与窗口重叠，否则 1429 天窗口里 0 行，无法进入面板
    delisted = [r for r in crypto
                if r["delisted"] and r["last_month"] >= WINDOW_START]
    # 优先要流动性和「死得晚」的（覆盖更多窗口），再补早退市的
    delisted.sort(key=lambda r: (-(r["last_month"] >= "2023-06"),
                                 -r["avg_daily_quote_volume"]))
    take(delisted, N_DELISTED, "delisted_overlap_window")

    take([r for r in equity if not r["delisted"]], N_EQUITY,
         "tokenized_equity_reference")

    # 兜底：不足 150 就在剩余存续加密里按成交额继续补
    if len(picked) < 150:
        take(live_usdt, 150 - len(picked), "live_crypto_fill")

    # 精确月份表：从 listing 拿，保证零 404
    print(f"[sel] 选中 {len(picked)}，取精确月份表…", flush=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from a01_universe import list_months  # noqa: E402

    with ThreadPoolExecutor(16) as ex:
        futs = {ex.submit(list_months, r["symbol"]): r for r in picked}
        for f in as_completed(futs):
            r = futs[f]
            r["months_available"] = f.result()

    for r in picked:
        r["delisted"] = bool(r["delisted"])
    return picked


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------

def fetch_symbol(rec: dict) -> dict:
    sym = rec["symbol"]
    avail = rec["months_available"]
    months = [m for m in avail if WINDOW_START <= m <= LAST_MONTHLY]

    t0 = time.time()
    rows: list[list[float]] = []
    if months:
        rows = D.monthly_daily(sym, months)

    # 2026-11 只有日线包；只对「11 月还在交易」的 symbol 补，
    # 否则 29 次 404 又是纯浪费。
    has_nov = (rec["last_month"] >= "2026-11"
               or not rec["delisted"])
    if has_nov and WINDOW_END == "2026-11":
        D._daily_fallback(sym, "2026-11", "futures/um", rows)

    # 去重 + 排序（月包边界与逐日补齐会重叠）
    dedup: dict[int, list[float]] = {}
    for r in rows:
        dedup[r[0]] = r
    series = [dedup[t] for t in sorted(dedup)]

    rec["rows"] = len(series)
    rec["download_seconds"] = round(time.time() - t0, 1)
    if series:
        rec["first_day"] = _ymd(series[0][0])
        rec["last_day"] = _ymd(series[-1][0])
        rec["n_months_with_data"] = len({_ym(t) for t in dedup})
        g = compute_gaps(sorted(dedup))
        rec["gaps"] = g["n_gaps"]
        rec["max_gap_days"] = g["max_gap_days"]
        rec["missing_days_total"] = g["missing_days"]
        rec["gap_detail"] = g["detail"][:20]
        D.to_engine_csv(series, ENGINE / f"{sym}.csv")
    else:
        rec["first_day"] = rec["last_day"] = None
        rec["n_months_with_data"] = 0
        rec["gaps"] = 0
        rec["max_gap_days"] = 0
        rec["missing_days_total"] = 0
        rec["gap_detail"] = []
    return rec


def _ym(ms: int) -> str:
    import datetime as dt
    d = dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)
    return f"{d.year:04d}-{d.month:02d}"


def _ymd(ms: int) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).date().isoformat()


def compute_gaps(ts: list[int]) -> dict:
    """真实缺口统计。

    永续 7×24 交易，日线应当「每一个自然日一根」。
    所以 expected 就是 [首日, 末日] 的全部自然日，缺失即为缺口。
    连续缺失 > 3 天才计为 1 个 gap（1~3 天可能是交易所维护/结算延迟），
    但缺失总天数照样全额统计——不隐藏。
    """
    import datetime as dt
    if not ts:
        return {"n_gaps": 0, "max_gap_days": 0, "missing_days": 0, "detail": []}
    days = [dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).date()
            for t in ts]
    have = set(days)
    cur = days[0]
    end = days[-1]
    missing_runs: list[tuple[str, str, int]] = []
    run_start = None
    n_missing = 0
    while cur <= end:
        if cur in have:
            if run_start is not None:
                missing_runs.append((run_start.isoformat(),
                                     (cur - dt.timedelta(days=1)).isoformat(),
                                     (cur - run_start).days))
                run_start = None
        else:
            n_missing += 1
            if run_start is None:
                run_start = cur
        cur += dt.timedelta(days=1)
    if run_start is not None:
        missing_runs.append((run_start.isoformat(), end.isoformat(),
                             (end - run_start).days + 1))
    big = [r for r in missing_runs if r[2] > 3]
    return {
        "n_gaps": len(big),
        "max_gap_days": max([r[2] for r in missing_runs], default=0),
        "missing_days": n_missing,
        "detail": [{"from": a, "to": b, "days": n} for a, b, n in big],
    }


def main() -> int:
    budget_s = 20 * 60
    t_start = time.time()

    _install_manifest_buffer()

    univ = json.loads((OUT / "universe.json").read_text(encoding="utf-8"))
    sel_path = OUT / "selection.json"
    if sel_path.is_file():
        sel = json.loads(sel_path.read_text(encoding="utf-8"))["symbols"]
        print(f"[fetch] 复用 selection.json（{len(sel)}）", flush=True)
    else:
        sel = build_selection(univ)
        sel_path.write_text(json.dumps(
            {"generated_by": "agents/a01_fetch_daily.py",
             "window": [WINDOW_START, WINDOW_END],
             "symbols": sel}, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"[fetch] 开始下载 {len(sel)} symbol，预算 {budget_s}s", flush=True)
    done: list[dict] = []
    with ThreadPoolExecutor(20) as ex:
        futs = {ex.submit(fetch_symbol, dict(r)): r["symbol"] for r in sel}
        for i, f in enumerate(as_completed(futs), 1):
            sym = futs[f]
            try:
                done.append(f.result())
            except Exception as exc:                          # noqa: BLE001
                print(f"  !! {sym} 失败: {exc}", flush=True)
                r = dict(next(x for x in sel if x["symbol"] == sym))
                r["failed"] = str(exc)[:200]
                r["rows"] = 0
                done.append(r)
            if i % 20 == 0:
                el = time.time() - t_start
                print(f"  {i}/{len(sel)} elapsed={el:.0f}s", flush=True)
                _flush_manifest()
            if time.time() - t_start > budget_s:
                print(f"[fetch] 到达预算，已收 {len(done)}，剩余留待续跑",
                      flush=True)
                for ff in futs:
                    ff.cancel()
                break

    _flush_manifest()

    # ---- coverage_daily.json ----
    cov = {}
    for r in done:
        cov[r["symbol"]] = {
            "months": r.get("n_months_with_data", 0),
            "first": r.get("first_day", "")[:7] if r.get("first_day") else None,
            "last": r.get("last_day", "")[:7] if r.get("last_day") else None,
            "rows": r.get("rows", 0),
            "gaps": r.get("gaps", 0),
            "delisted": (r.get("delist_month") or None),
            "asset_class": r.get("asset_class"),
            "first_day": r.get("first_day"),
            "last_day": r.get("last_day"),
            "max_gap_days": r.get("max_gap_days", 0),
            "missing_days_total": r.get("missing_days_total", 0),
            "gap_detail": r.get("gap_detail", []),
            "pick_reason": r.get("pick_reason"),
            "avg_daily_quote_volume": r.get("avg_daily_quote_volume"),
        }
    (OUT / "coverage_daily.json").write_text(
        json.dumps(cov, ensure_ascii=False, indent=0), encoding="utf-8")

    ok = [r for r in done if r.get("rows", 0) > 0]
    dl = [r for r in ok if r["delisted"]]
    print(f"[fetch] 完成 {len(ok)}/{len(sel)} 有数据，退市 {len(dl)}，"
          f"总行数 {sum(r['rows'] for r in ok)}", flush=True)
    print(f"[fetch] 总耗时 {time.time() - t_start:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
