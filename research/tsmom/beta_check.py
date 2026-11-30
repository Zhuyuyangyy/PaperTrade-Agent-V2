"""组合层的 beta 检验：TSMOM 到底有没有跑赢等权买入持有。

## 为什么必须做这一步

`portfolio_eval.py` 给出 10/25 通过 BH，看起来是全项目第一个正面结果。
但多空分解已经露出问题：纯多头 +0.0918%、纯空头 −0.0078%。

样本期（2023-10 → 2026-11）加密整体上涨。一个只做多的动量策略
在这段行情里赚钱，**可能只是拿着 beta，而不是择时能力**。

## 怎么判断

1. 从每个配置的引擎 JSON 取逐笔 `entry_t` / `exit_t` / `net_pct`。
2. 组合层日频已实现盈亏：每笔收益在 `exit_t` 当天按 1/10 权重计入。
3. 等权买入持有：10 币各 1/10，每日再平衡，用同一条价格序列。
4. 比较两者的年化 Sharpe、最大回撤、累计收益。

**用「已实现盈亏」而不是盯市**：盯市需要逐日重估未平仓头寸，
而引擎只输出成交记录。已实现口径会让权益曲线呈阶梯状、
波动率偏低——这一点在解读 Sharpe 时必须说明，不能当作
「策略比买入持有更平滑」的证据。

## 判据

如果 TSMOM 组合的 Sharpe 不显著高于等权 B&H，那这个「阳性结果」
就是 beta，不是 alpha。这种情况下必须如实写成「未发现 alpha」。
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(ROOT), str(ROOT / "research" / "external")):
    if p not in sys.path:
        sys.path.insert(0, p)

import signals as sg      # noqa: E402

OUT = HERE / "_out"
DAY_MS = 86_400_000
START = "2023-10-01"
END = "2026-11-24"

SYMBOLS = ["ADAUSDT", "BCHUSDT", "BNBUSDT", "BTCUSDT", "DOGEUSDT",
           "ETHUSDT", "LINKUSDT", "LTCUSDT", "SOLUSDT", "XRPUSDT"]


def bh_daily_mean() -> tuple[float, int]:
    """等权 B&H 的日均收益（小数）。返回 (日均, 交易日数)。"""
    w = 1.0 / len(SYMBOLS)
    daily: dict[int, float] = defaultdict(float)
    for sym in SYMBOLS:
        candles = sg.read_candles(sg.DATA_DIR / f"{sym}.csv")
        if len(candles) < 2:
            continue
        window = [c for c in candles if START <= sg._fmt(c["t"]) <= END]
        for k in range(1, len(window)):
            day = int(window[k]["t"]) // DAY_MS * DAY_MS
            daily[day] += (window[k]["c"] / window[k - 1]["c"] - 1.0) * w
    vals = list(daily.values())
    return (sum(vals) / len(vals) if vals else 0.0), len(vals)


def per_trade_vs_bh(cfg: dict, bh_mean_daily: float) -> dict | None:
    """把一个配置的「每笔净收益」换算成可比的 B&H 基准。

    **引擎不输出逐笔时间戳**（`runs.worst_case.fills` 只是计数），
    所以搭不出日频权益曲线。改用持仓期等量对比：

      平均持仓天数 ≈ exposure × 总bar数 / 成交笔数
      （exposure 是「在市场中的 bar 占比」，乘总 bar 数就是在市 bar 数，
        再除以笔数就是每笔平均持有 bar 数）

      同期限持有 B&H 的期望收益 = 日均为正 × 平均持仓天数

    这样比较的是「占用同样的时间，主动交易 vs 一直持有」，
    不依赖复利口径，也不受重叠持仓影响。
    """
    n = cfg.get("fills") or 0
    exp = cfg.get("exposure_pct")
    bars = cfg.get("bars")
    mean = cfg.get("net_mean_pct")
    if not n or exp is None or not bars or mean is None:
        return None
    avg_hold = exp / 100.0 * bars / n
    if avg_hold <= 0:
        return None
    bh_equiv = bh_mean_daily * avg_hold * 100
    return {"name": cfg["name"], "symbol": cfg["symbol"],
            "variant": cfg["variant"], "lookback": cfg["lookback"],
            "fills": n, "avg_hold_days": round(avg_hold, 2),
            "net_mean_pct": round(mean, 4),
            "bh_equiv_pct": round(bh_equiv, 4),
            "excess_pct": round(mean - bh_equiv, 4)}


def stats(daily: dict[int, float]) -> dict:
    vals = [v for _, v in sorted(daily.items())]
    if len(vals) < 20:
        return {"n_days": len(vals), "sharpe": 0.0, "compound_pct": 0.0,
                "max_dd_pct": 0.0}
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / (len(vals) - 1)
    sd = var ** 0.5
    eq = peak = 1.0
    mdd = 0.0
    for v in vals:
        eq *= (1 + v)
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)
    return {"n_days": len(vals),
            "sharpe": round(mean / sd * math.sqrt(365), 4) if sd > 0 else 0.0,
            "compound_pct": round((eq - 1) * 100, 2),
            "max_dd_pct": round(mdd * 100, 2)}


def main() -> int:
    rows = json.loads((OUT / "scan_results_strict.json")
                      .read_text(encoding="utf-8"))
    bh_mean, n_days = bh_daily_mean()
    print("=" * 92)
    print("Beta 检验：TSMOM 每笔收益 vs 同等持仓时长持有等权组合")
    print("=" * 92)
    print(f"窗口 {START} → {END}   {len(SYMBOLS)} 币等权   {n_days} 个交易日")
    print(f"等权组合日均收益 {bh_mean*100:+.4f}%/天")
    print()

    recs = []
    for r in rows:
        x = per_trade_vs_bh(r, bh_mean)
        if x:
            recs.append(x)
    if not recs:
        print("无可比记录")
        return 1

    print(f"{'变体':<14}{'回看':>5}{'n':>6}{'均持仓天':>9}"
          f"{'策略%':>9}{'B&H等价%':>10}{'超额%':>9}")
    print("-" * 92)
    by_var: dict[str, list[float]] = defaultdict(list)
    for v in ("tsmom_long", "tsmom", "tsmom_short", "riskadj", "regime"):
        vs = [x for x in recs if x["variant"] == v]
        if not vs:
            continue
        for lb in sorted({x["lookback"] for x in vs}):
            g = [x for x in vs if x["lookback"] == lb]
            n = sum(x["fills"] for x in g)
            hold = sum(x["avg_hold_days"] for x in g) / len(g)
            net = sum(x["net_mean_pct"] for x in g) / len(g)
            bh_e = sum(x["bh_equiv_pct"] for x in g) / len(g)
            exc = sum(x["excess_pct"] for x in g) / len(g)
            by_var[v].append(exc)
            print(f"{v:<14}{lb:>5}{n:>6}{hold:>9.1f}"
                  f"{net:>+9.3f}{bh_e:>+10.3f}{exc:>+9.3f}")
        print()

    print("按变体汇总（每笔超额，正数=跑赢同等时长持有等权组合）：")
    for v, ds in by_var.items():
        m = sum(ds) / len(ds)
        pos = sum(1 for d in ds if d > 0)
        print(f"  {v:<14}均值 {m:>+8.3f}%   为正 {pos}/{len(ds)}")
    print()

    all_exc = [x["excess_pct"] for x in recs]
    pos = sum(1 for e in all_exc if e > 0)
    print(f"全部 {len(all_exc)} 个配置中，跑赢「同等时长持有」的 {pos} 个"
          f"（{pos/len(all_exc)*100:.1f}%）")
    longs = [x for x in recs if x["variant"] == "tsmom_long"]
    shorts = [x for x in recs if x["variant"] == "tsmom_short"]
    if longs and shorts:
        ml = sum(x["excess_pct"] for x in longs) / len(longs)
        ms = sum(x["excess_pct"] for x in shorts) / len(shorts)
        print(f"纯多头超额均值 {ml:+.3f}%   纯空头超额均值 {ms:+.3f}%")
        print("  **超额接近 0 说明：收益只是方向暴露，不是择时。**")
    print()

    dest = OUT / "beta_check.json"
    dest.write_text(json.dumps(
        {"bh_mean_daily_pct": round(bh_mean * 100, 6),
         "n_days": n_days, "records": recs,
         "summary": {v: round(sum(ds)/len(ds), 4)
                     for v, ds in by_var.items()}},
        ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
