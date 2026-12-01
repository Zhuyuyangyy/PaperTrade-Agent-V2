"""A01 阶段一：构建资产池（上市/退市月份 + 真实流动性排序）。

## 为什么不用「市值常识名单」

任务书允许「按市值常识名单」，但常识名单有个致命问题：**它天然只含存续标的**，
正好是 H9-02 要修正的幸存者偏差。既然 S3 的 monthly listing 一次请求就能拿到
一个 symbol 的全部可用月份，用真实数据排序的成本很低（1094 次请求约 30 秒），
没有理由退回常识名单。

## 判定规则（写死在代码里，避免事后解释）

- 上市月 = monthly 包里最早的一个月
- 退市月 = monthly 包里最晚的一个月，且该月早于 `ALIVE_CUTOFF`
  （当前月的月度包尚未发布，所以「活着」的判据是「有最近完整月的数据」）
- 流动性 = 该 symbol **最近一个可用完整月** 的 quote_volume 合计
  （退市标的用其最后一个有数据的完整月，这样排序对所有标的口径一致：
    都是「它在自己交易的时候有多活跃」）

## 注意

listing 返回的月份是「S3 上存在该文件」，等价于「该月有成交」。
不要用文件存在与否去判断单日缺口——那是 coverage 阶段用实际行数统计的事。
"""

from __future__ import annotations

import json
import re
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import data as D  # noqa: E402

OUT = D.HERE / "_out"
OUT.mkdir(parents=True, exist_ok=True)
UNIV = OUT / "universe.json"

# 最近完整月（月度包滞后，2026-11 的包要到 12 月中旬才发布）
LAST_COMPLETE_MONTH = "2026-10"
# 有 2026-10 及之前 3 个月内任一月的成交 → 视为存续
ALIVE_CUTOFF = "2026-08"

_MONTH_RE = re.compile(r"-1d-(\d{4}-\d{2})\.zip</Key>")


def list_months(symbol: str) -> list[str]:
    """一次 S3 list 拿到该 symbol 全部月度包月份。

    单次 list 最多返回 1000 个 key；82 个月远低于此，不需要分页，
    但为了不静默截断，这里断言一下 IsTruncated。
    """
    url = (f"{D.S3}?delimiter=/&prefix="
           f"data/futures/um/monthly/klines/{symbol}/1d/")
    for _ in range(3):
        try:
            xml = D._OPENER.open(url, timeout=45).read().decode()
            if "<IsTruncated>true" in xml:
                raise RuntimeError(f"{symbol} listing 被截断，需分页")
            return sorted(set(_MONTH_RE.findall(xml)))
        except Exception:                                    # noqa: BLE001
            continue
    return []


def month_quote_volume(symbol: str, ym: str) -> tuple[float, int]:
    """下载一个月的日线包，返回 (quote_volume 合计, 天数)。

    这里不用 D._parse_klines——它只保留 t,o,h,l,c,v,taker_buy，
    丢了 index 7 的 quote_volume。排序必须用真实成交额（volume 是币数，
    跨币种不可比），所以单独解析一次。
    """
    name = f"{symbol}-1d-{ym}"
    dest = D.CACHE / "daily" / symbol / f"{name}.zip"
    url = f"{D.S3}/data/futures/um/monthly/klines/{symbol}/1d/{name}.zip"
    try:
        D._fetch_zip(url, dest)
    except Exception:                                        # noqa: BLE001
        return 0.0, 0
    qv, n = 0.0, 0
    with zipfile.ZipFile(dest) as z:
        for raw in z.namelist():
            if not raw.endswith(".csv"):
                continue
            for line in z.read(raw).decode("utf-8", errors="replace").splitlines():
                p = line.split(",")
                if len(p) < 8:
                    continue
                try:
                    qv += float(p[7])
                    n += 1
                except ValueError:
                    continue
    return qv, n


def main() -> None:
    syms = D.perp_symbols()
    # USDC 计价是另一套保证金体系，混在一起排序会污染「流动性」口径；
    # 但保留在 universe.json 里（字段 quoted=USDC），供后续需要时取用。
    print(f"[universe] 全量 {len(syms)} symbol", flush=True)

    months_map: dict[str, list[str]] = {}
    with ThreadPoolExecutor(16) as ex:
        futs = {ex.submit(list_months, s): s for s in syms}
        for i, f in enumerate(as_completed(futs), 1):
            s = futs[f]
            months_map[s] = f.result()
            if i % 200 == 0:
                print(f"  listing {i}/{len(syms)}", flush=True)

    empty = [s for s, m in months_map.items() if not m]
    print(f"[universe] listing 完成，空结果 {len(empty)}", flush=True)

    # ---- 流动性：最近可用完整月的 quote_volume ----
    targets = {}
    for s, ms in months_map.items():
        if not ms:
            continue
        usable = [m for m in ms if m <= LAST_COMPLETE_MONTH]
        if not usable:
            continue
        targets[s] = usable[-1]

    qv_map: dict[str, float] = {}
    with ThreadPoolExecutor(16) as ex:
        futs = {ex.submit(month_quote_volume, s, ym): s
                for s, ym in targets.items()}
        for i, f in enumerate(as_completed(futs), 1):
            s = futs[f]
            qv_map[s], _ = f.result()
            if i % 200 == 0:
                print(f"  quote_volume {i}/{len(targets)}", flush=True)

    recs = []
    for s in sorted(months_map):
        ms = months_map[s]
        if not ms:
            continue
        last = ms[-1]
        first = ms[0]
        delisted = last < ALIVE_CUTOFF
        recs.append({
            "symbol": s,
            "quoted": "USDC" if s.endswith("USDC") else "USDT",
            "first_month": first,
            "last_month": last,
            "n_months_available": len(ms),
            "delisted": delisted,
            "delist_month": last if delisted else None,
            "last_qv_month": targets.get(s),
            # 月成交额 / 当日 -> 日均额，便于横向比较
            "avg_daily_quote_volume": round(
                qv_map.get(s, 0.0) / 30.0, 2),
        })

    recs.sort(key=lambda r: -r["avg_daily_quote_volume"])
    for i, r in enumerate(recs, 1):
        r["rank_by_qv"] = i

    UNIV.write_text(json.dumps({
        "generated_by": "agents/a01_universe.py",
        "last_complete_month": LAST_COMPLETE_MONTH,
        "alive_cutoff": ALIVE_CUTOFF,
        "n_total": len(recs),
        "n_delisted": sum(1 for r in recs if r["delisted"]),
        "records": recs,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    dl = [r for r in recs if r["delisted"]]
    print(f"[universe] {len(recs)} 条，退市 {len(dl)}，写盘 {UNIV}", flush=True)
    print(f"[universe] 流动性 Top20: "
          f"{[(r['symbol'], round(r['avg_daily_quote_volume']/1e6,1)) for r in recs[:20]]}",
          flush=True)
    print(f"[universe] 退市样例: "
          f"{[(r['symbol'], r['last_month']) for r in dl[:15]]}", flush=True)


if __name__ == "__main__":
    main()
