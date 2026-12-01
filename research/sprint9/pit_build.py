"""Sprint 9 / A05：Point-in-Time Universe 构建器。

## 设计要点

### 1. 为什么先「列举」再「下载」
Binance S3 支持 `?prefix=...&max-keys=1000` 直列对象名。
`data/futures/um/monthly/klines/<SYMBOL>/1d/` 下每个已发布月份一个 zip，
所以**一次请求就能拿到该 symbol 的完整月份清单**。

这很重要：1094 个 symbol 全部判定上市/退市只要 1094 次请求（约 2 分钟），
而「先下载再判月份」需要 2 万次下载（半小时以上），且下载失败会被误判成退市。
**清单是元数据，比数据本身可靠。**

### 2. 为什么不用今天的排行榜回溯
任务书红线：`H9-02` 的机制是「只保留存续标的会系统性地高估多头」。
任何用 2026-11 的成分去回测 2021 的做法都会把已退市的长尾抹掉。
本模块的月份清单天然是 PIT 的——S3 上某月的 zip 存在，就说明那个月确实有交易。

### 3. 分批幂等
- `list`  阶段：每个 symbol 的月份清单落 `_cache/pit_listing/<SYM>.json`，命中跳过
- `panel` 阶段：每个 symbol 的月度聚合落 `_cache/pit_monthly/<SYM>.json`，命中跳过
- `build` 阶段：从上面两层纯本地计算，不再触网
任意阶段中断后重跑只会补缺失部分。

用法：
    python pit_build.py list  [--symbols N] [--workers 32]
    python pit_build.py panel [--symbols N] [--workers 32] [--budget-sec 1200]
    python pit_build.py build
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import http.client
import json
import os
import re
import statistics
import sys
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
CACHE = HERE / "_cache"
LIST_CACHE = CACHE / "pit_listing"
PANEL_CACHE = CACHE / "pit_monthly"
DAILY = CACHE / "daily"
OUT = HERE / "_out"

HOST = "s3-ap-northeast-1.amazonaws.com"
BASE = "/data.binance.vision"
PREFIX = "data/futures/um/monthly/klines"

START_YM = "2020-01"
END_YM = "2026-11"
CUTOFF_LISTED = "2026-09"      # last_month <= 此值 → 判定退市（距 END 超 2 个月）

_tl = threading.local()


def _conn() -> http.client.HTTPSConnection:
    """每线程一个 keep-alive 连接。

    实测：urllib 每次新建 TLS 握手 → 0.45 req/s；keep-alive → 13 req/s。
    没有这一步，两万次下载要跑 12 小时。
    """
    if not hasattr(_tl, "c"):
        _tl.c = http.client.HTTPSConnection(HOST, timeout=45)
    return _tl.c


def _reset_conn() -> None:
    try:
        _tl.c.close()
    except Exception:                                    # noqa: BLE001
        pass
    _tl.c = http.client.HTTPSConnection(HOST, timeout=45)


def http_get(path: str, *, retries: int = 4) -> bytes | None:
    """GET 一个对象。404 返回 None（真实不存在），网络错误重试后抛。"""
    last = None
    for k in range(retries):
        try:
            c = _conn()
            c.request("GET", path)
            r = c.getresponse()
            body = r.read()
            if r.status == 200:
                return body
            if r.status == 404:
                return None
            raise RuntimeError(f"HTTP {r.status}")
        except Exception as exc:                          # noqa: BLE001
            last = exc
            _reset_conn()
            time.sleep(0.4 * (2 ** k))
    raise last if last else RuntimeError("http_get failed")


# ---------------------------------------------------------------------------
# 阶段 1：列举每个 symbol 已发布的月份
# ---------------------------------------------------------------------------

def _atomic_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def list_months(symbol: str) -> dict:
    """该 symbol 在 S3 上有日线月包的全部月份。"""
    p = LIST_CACHE / f"{symbol}.json"
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    # 中文 symbol（如「哈基米USDT」）必须 URL 编码，否则 S3 直接 400
    qs = quote(symbol, safe="")
    months, marker, err = [], "", None
    for _ in range(6):
        q = (f"?prefix={PREFIX}/{qs}/1d/&max-keys=1000"
             + (f"&marker={quote(marker, safe='')}" if marker else ""))
        try:
            raw = http_get(f"{BASE}/{q}")
        except Exception as exc:                          # noqa: BLE001
            err = str(exc)
            break
        if raw is None:
            break
        xml = raw.decode("utf-8", errors="replace")
        months += re.findall(r"-1d-(\d{4}-\d{2})\.zip<", xml)
        if "<IsTruncated>true" not in xml:
            break
        m = re.search(r"<NextMarker>([^<]+)</NextMarker>", xml)
        if not m:
            break
        marker = m.group(1)
    rec = {"symbol": symbol, "months": sorted(set(months))}
    if err:
        rec["error"] = err                            # 不写缓存，下次重试
        return rec
    _atomic_json(p, rec)
    return rec


def stage_list(symbols: list[str], workers: int) -> dict:
    LIST_CACHE.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    done = [0]
    res = {}

    def work(s):
        r = list_months(s)
        done[0] += 1
        if done[0] % 100 == 0:
            el = time.time() - t0
            print(f"  listing {done[0]}/{len(symbols)}  {el:.0f}s "
                  f"({done[0]/el:.1f}/s)", flush=True)
        return r

    with cf.ThreadPoolExecutor(workers) as ex:
        for r in ex.map(work, symbols):
            res[r["symbol"]] = r
    bad = [s for s, r in res.items() if r.get("error")]
    print(f"[list] {len(res)} symbols, 报错 {len(bad)} 个, 耗时 {time.time()-t0:.0f}s")
    if bad:
        print(f"[list] 报错样例: {bad[:5]}")
    return res


# ---------------------------------------------------------------------------
# 阶段 2：月度聚合（流动性标签所需的 quote_volume / 振幅）
# ---------------------------------------------------------------------------

def _parse_csv(raw: bytes) -> list[list[float]]:
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line or line[0].isalpha():
            continue
        p = line.split(",")
        if len(p) < 9:
            continue
        try:
            t = int(p[0])
            if t > 10**14:                # 2025 起 Binance 改微秒
                t //= 1000
            out.append([t, float(p[1]), float(p[2]), float(p[3]),
                        float(p[4]), float(p[5]), float(p[7])])   # o,h,l,c,v,qv
        except (ValueError, IndexError):
            continue
    return out


def month_agg(symbol: str, ym: str) -> dict | None:
    """下载单月月包并聚合。返回 None 表示该月包不存在。"""
    dest = DAILY / symbol / f"{symbol}-1d-{ym}.zip"
    if dest.is_file() and dest.stat().st_size > 0:
        raw = dest.read_bytes()
    else:
        raw = http_get(f"{BASE}/{PREFIX}/{quote(symbol, safe='')}/1d/"
                       f"{quote(symbol, safe='')}-1d-{ym}.zip")
        if raw is None:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".zip.part")
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
    try:
        z = zipfile.ZipFile(__import__("io").BytesIO(raw))
    except zipfile.BadZipFile:
        dest.unlink(missing_ok=True)
        return None
    rows = []
    for n in z.namelist():
        if n.endswith(".csv"):
            rows += _parse_csv(z.read(n))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0])
    qv = [r[6] for r in rows]
    amp = [(r[2] - r[3]) / r[4] for r in rows if r[4] > 0]
    return {
        "ym": ym, "ndays": len(rows),
        "qv_mean": statistics.fmean(qv),
        "qv_med": statistics.median(qv),
        "amp_mean": statistics.fmean(amp) if amp else None,
        "close_first": rows[0][4], "close_last": rows[-1][4],
        "day_first": rows[0][0], "day_last": rows[-1][0],
    }


def panel_symbol(symbol: str, months: list[str], budget: dict) -> dict:
    """把一个 symbol 的所有月聚合成一条记录。budget 用于限时。"""
    p = PANEL_CACHE / f"{symbol}.json"
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    rec = {"symbol": symbol, "months": {}}
    for ym in months:
        if budget["deadline"] and time.time() > budget["deadline"]:
            return {"symbol": symbol, "months": rec["months"], "truncated": True}
        try:
            a = month_agg(symbol, ym)
        except Exception as exc:                       # noqa: BLE001
            rec.setdefault("errors", []).append(f"{ym}:{type(exc).__name__}")
            continue
        if a:
            rec["months"][ym] = a
    if "errors" in rec:
        return rec                                    # 有错不落盘，下次重试
    _atomic_json(p, rec)
    return rec


def stage_panel(symbols: list[str], workers: int, budget_sec: int) -> None:
    PANEL_CACHE.mkdir(parents=True, exist_ok=True)
    listing = {}
    for s in symbols:
        f = LIST_CACHE / f"{s}.json"
        if f.is_file():
            listing[s] = json.loads(f.read_text(encoding="utf-8"))["months"]
    budget = {"deadline": time.time() + budget_sec if budget_sec else None}
    t0 = time.time()
    done = [0]

    def work(s):
        months = [m for m in listing.get(s, []) if START_YM <= m <= "2026-10"]
        r = panel_symbol(s, months, budget)
        done[0] += 1
        if done[0] % 25 == 0:
            el = time.time() - t0
            print(f"  panel {done[0]}/{len(symbols)}  {el:.0f}s", flush=True)
        return r

    with cf.ThreadPoolExecutor(workers) as ex:
        list(ex.map(work, symbols))
    print(f"[panel] 完成 {time.time()-t0:.0f}s")


# ---------------------------------------------------------------------------
# 阶段 3：2026-11 的日包抽样（月包要到 12 月中旬才发布）
# ---------------------------------------------------------------------------

NOV_CACHE = CACHE / "pit_nov"
DAILY_K = "data/futures/um/daily/klines"
# 均匀撒在月初/月中/月末，避免只取到某一段行情
NOV_DAYS = ["2026-11-03", "2026-11-08", "2026-11-13",
            "2026-11-18", "2026-11-23", "2026-11-28"]


def nov_symbol(symbol: str) -> dict:
    """用 6 个采样日估 11 月的日均成交额。

    为什么抽样而不是全月 30 天：937 个存续 symbol × 30 天 = 2.8 万次请求，
    而 6 天只要 5600 次。日均成交额的抽样误差随根号下降，
    6 天足够做「是否进入前 50%」的分层判断（本阶段唯一的用途）。
    在报告里标注 `sampled_6d`，下游若要精确值应等月包发布后重跑。
    """
    p = NOV_CACHE / f"{symbol}.json"
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    qs = quote(symbol, safe="")
    rows = []
    for d in NOV_DAYS:
        try:
            raw = http_get(f"{BASE}/{DAILY_K}/{qs}/1d/{qs}-1d-{d}.zip")
        except Exception:                             # noqa: BLE001
            continue
        if raw is None:
            continue
        try:
            z = zipfile.ZipFile(__import__("io").BytesIO(raw))
        except zipfile.BadZipFile:
            continue
        for n in z.namelist():
            if n.endswith(".csv"):
                rows += _parse_csv(z.read(n))
    if not rows:
        rec = {"symbol": symbol, "days": 0}
        _atomic_json(p, rec)
        return rec
    rows.sort(key=lambda r: r[0])
    amp = [(r[2] - r[3]) / r[4] for r in rows if r[4] > 0]
    rec = {
        "symbol": symbol, "ym": "2026-11", "days": len(rows),
        "qv_mean": statistics.fmean([r[6] for r in rows]),
        "amp_mean": statistics.fmean(amp) if amp else None,
        "close_first": rows[0][4], "close_last": rows[-1][4],
    }
    _atomic_json(p, rec)
    return rec


def stage_nov(symbols: list[str], workers: int, budget_sec: int) -> None:
    NOV_CACHE.mkdir(parents=True, exist_ok=True)
    alive = []
    for s in symbols:
        f = LIST_CACHE / f"{s}.json"
        if not f.is_file():
            continue
        ms = json.loads(f.read_text(encoding="utf-8"))["months"]
        if ms and ms[-1] >= "2026-10":
            alive.append(s)
    print(f"[nov] 存续 symbol {len(alive)}", flush=True)
    deadline = time.time() + budget_sec if budget_sec else None
    t0 = time.time()
    done = [0]

    def work(s):
        if deadline and time.time() > deadline:
            return
        nov_symbol(s)
        done[0] += 1
        if done[0] % 50 == 0:
            print(f"  nov {done[0]}/{len(alive)} {time.time()-t0:.0f}s", flush=True)

    with cf.ThreadPoolExecutor(workers) as ex:
        list(ex.map(work, alive))
    print(f"[nov] 完成 {done[0]}/{len(alive)}  {time.time()-t0:.0f}s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["list", "panel", "nov", "build", "status"])
    ap.add_argument("--symbols", type=int, default=0)
    ap.add_argument("--workers", type=int, default=32)
    ap.add_argument("--budget-sec", type=int, default=0)
    args = ap.parse_args()

    syms = json.loads((HERE / "_tmp" / "perp_symbols.json")
                      .read_text(encoding="utf-8"))["symbols"]
    if args.symbols:
        syms = syms[:args.symbols]

    if args.stage == "list":
        stage_list(syms, args.workers)
    elif args.stage == "panel":
        stage_panel(syms, args.workers, args.budget_sec)
    elif args.stage == "nov":
        stage_nov(syms, args.workers, args.budget_sec)
    elif args.stage == "status":
        nl = len(list(LIST_CACHE.glob("*.json"))) if LIST_CACHE.is_dir() else 0
        npn = len(list(PANEL_CACHE.glob("*.json"))) if PANEL_CACHE.is_dir() else 0
        print(f"listing 缓存 {nl}/{len(syms)}    panel 缓存 {npn}/{len(syms)}")
    else:
        print("build 见 pit_build_report.py")


if __name__ == "__main__":
    main()
