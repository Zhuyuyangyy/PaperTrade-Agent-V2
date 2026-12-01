"""A17 · 抓取真样本外日线（2026-11-01 之后），**PIT 池子**。

## 与上一版的唯一区别：池子怎么选

上一版按 **2026-12-01 的 24h 成交额** 从 519 个里取前 200。
这是前视（look-ahead）：选中的都是过去 3 个月成交额暴增的标的，
而成交额暴增往往伴随价格暴涨。mom20 做多"20 日涨幅最强"，
于是它同时在用"涨幅"当筛选条件和当信号，测出来 +116bp/日 全是假的。

| 标的 | 前 20 日均额 | 末 20 日均额 | 放大 |
|---|---:|---:|---:|
| FIGHTUSDT | $1.02M | $81.6M | 80× |
| EVAAUSDT | $7.58M | $601M | 79× |

这一版改成：**先拉全池 519 个的历史，再在每一天按「当时可见的 20 日均额」
排名取前 200**。这样池子只依赖当日及之前的数据，才是真正的 PIT。

## 代价

请求量从 200 个涨到 519 个（约 2.6 倍），预计 20 分钟。
换取的是：mom20 那个可疑的正值能被干净地检验一次。

## 预热期

从 2026-09-01 起拉，但**只用来算 20 日均额与信号，不参与盈亏评估**。
评估窗口固定为 2026-11-01 之后。

## 未收盘日

`daily_from_1h` 现在会丢弃当日不足 24 根 1h bar 的那一天。
拉取时刻若在 UTC 06:32，2026-12-01 会被正确丢弃。
"""
from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fetch_live as F                                    # noqa: E402

SPRINT = HERE.parents[1]
CACHE = SPRINT / "_cache" / "oos"
CACHE.mkdir(parents=True, exist_ok=True)

WARM_START_MS = 1788220800000     # 2026-09-01 00:00 UTC
EVAL_START_MS = 1793491200000     # 2026-11-01 00:00 UTC
KEEP_TOP = 200                    # 每日 PIT 排名保留数，仅作参考写进 meta


def main() -> None:
    t0 = time.time()
    pool = F.crypto_perps()
    print(f"crypto 永续 {len(pool)}（全池拉取，不再按末日额预筛）", flush=True)

    now_ms = int(time.time() * 1000)
    out: dict[str, list] = {}
    fails: list[dict] = []

    def one(sym: str):
        try:
            rows = F.klines_1h(sym, WARM_START_MS, now_ms)
            days = F.daily_from_1h(rows, now_ms)
            return sym, days
        except Exception as exc:                          # noqa: BLE001
            fails.append({"symbol": sym, "error": str(exc)[:100]})
            return sym, []

    done = 0
    with ThreadPoolExecutor(max_workers=5) as ex:
        for sym, days in ex.map(one, pool):
            done += 1
            if len(days) >= 40:            # 覆盖预热 + 评估的大部分
                out[sym] = days
            if done % 50 == 0:
                print(f"  {done}/{len(pool)} kept={len(out)} "
                      f"({time.time()-t0:.0f}s)", flush=True)

    p = CACHE / "daily_oos.json"
    p.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")

    # 记录 PIT 池子规模，便于复核
    import numpy as np
    days_union = sorted({r[0] for s in out.values() for r in s})
    pit_sizes = []
    for d in days_union:
        cnt = 0
        for s, rows in out.items():
            hist = [r[5] for r in rows if r[0] <= d][-20:]
            if len(hist) >= 20 and float(np.mean(np.log(np.maximum(hist, 1.0)))) \
                    >= float(np.log(1e6)):
                cnt += 1
        pit_sizes.append([d, cnt])

    meta = {
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "warm_start": "2026-09-01", "eval_start": "2026-11-01",
        "research_end": F.RESEARCH_END,
        "pool_mode": "PIT：每日按当时可见的 20 日均额排名，不用末日额",
        "symbols_kept": len(out), "symbols_requested": len(pool),
        "n_failures": len(fails), "failures": fails[:20],
        "seconds": round(time.time() - t0, 1),
        "pit_eligible_min": min((c for _, c in pit_sizes), default=0),
        "pit_eligible_max": max((c for _, c in pit_sizes), default=0),
        "pit_eligible_last": pit_sizes[-1][1] if pit_sizes else 0,
        "note": ("池子已剔除 TRADIFI（股票/商品/外汇/指数代币），只留 "
                 "underlyingType=COIN 的 PERPETUAL；未收盘日已丢弃"),
    }
    (CACHE / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in meta.items() if k != "failures"},
                     ensure_ascii=False, indent=1))
    print(f"saved {p} {p.stat().st_size/1e6:.1f}MB")


if __name__ == "__main__":
    main()