"""A17 · 抓取真样本外日线（2026-11-01 之后）并落盘。

设计要点：

1. **预热期从 2026-09-01 开始**：rev1 需要 20 日均成交额分层、
   需要 1 日收益。10 月的数据属于研究期内（已被看过），
   这里**只用来算分层与均额，不用于评估盈亏**。
   盈亏只统计 2026-11-01 之后的 bar。
2. 分母用 1h 聚合，避免直接拿 1d K 线（1d 的日切点是 UTC 00:00，
   与研究的日线口径一致，但 1h 聚合能顺带拿到日内波动，后续可用）。
3. 池子先按 crypto-perp 过滤，再按 24h 成交额取前 N，
   因为长尾币在样本外只有几天数据、且 $5 最小名义额下不可成交。
"""
from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fetch_live as F                                    # noqa: E402

SPRINT = HERE.parents[1]
CACHE = SPRINT / "_cache" / "oos"
CACHE.mkdir(parents=True, exist_ok=True)

WARM_START_MS = 1788220800000     # 2026-09-01 00:00 UTC，预热
EVAL_START_MS = 1793491200000     # 2026-11-01 00:00 UTC，评估起点
TOP_N = 200


def main() -> None:
    t0 = time.time()
    pool = F.crypto_perps()
    print(f"crypto 永续 {len(pool)}", flush=True)

    # 按 24h 成交额排序取前 N，减少长尾噪声与请求量
    tick = F.get(f"{F.FAPI}/fapi/v1/ticker/24hr")
    qv = {d["symbol"]: float(d["quoteVolume"]) for d in tick
          if d["symbol"].endswith("USDT")}
    ranked = sorted((s for s in pool if s in qv),
                    key=lambda s: qv[s], reverse=True)[:TOP_N]
    print(f"按 24h 额取前 {len(ranked)}", flush=True)

    now_ms = int(time.time() * 1000)
    out: dict[str, list] = {}
    fails: list[dict] = []

    def one(sym: str) -> tuple[str, list]:
        try:
            rows = F.klines_1h(sym, WARM_START_MS, now_ms)
            return sym, F.daily_from_1h(rows)
        except Exception as exc:                          # noqa: BLE001
            fails.append({"symbol": sym, "error": str(exc)[:100]})
            return sym, []

    done = 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        for sym, days in ex.map(one, ranked):
            done += 1
            if len(days) >= 40:            # 至少覆盖预热+评估的大部分
                out[sym] = days
            if done % 25 == 0:
                print(f"  {done}/{len(ranked)} kept={len(out)}", flush=True)

    # 落盘：dict[sym] -> list[[day_ms,o,h,l,c,qv]]
    p = CACHE / "daily_oos.json"
    p.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    meta = {
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "warm_start": "2026-09-01", "eval_start": "2026-11-01",
        "research_end": F.RESEARCH_END,
        "symbols_kept": len(out), "symbols_requested": len(ranked),
        "failures": fails[:20], "n_failures": len(fails),
        "seconds": round(time.time() - t0, 1),
        "note": "池子已剔除 TRADIFI（股票/商品/外汇/指数代币），只留 underlyingType=COIN 的 PERPETUAL",
    }
    (CACHE / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(meta, ensure_ascii=False, indent=1))
    print(f"saved {p} {p.stat().st_size/1e6:.1f}MB")


if __name__ == "__main__":
    main()