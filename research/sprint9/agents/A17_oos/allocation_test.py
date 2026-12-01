"""不靠 alpha 的赚钱路径：T-bill 打底 + 小比例 BTC 配置。

## 为什么做这个

13 个方向全灭，公开价量里没有可提取的 edge。用户目标仍是赚钱，
那就放弃「预测」，改用「配置」：无风险利率打底，小比例承担市场 beta。
这不是策略，是资产配置——不需要任何因子有效，只需要 BTC 长期上行。

## 口径

- BTC 真实日收益：panel.npz 主 BTCUSDT，2024-01-01 → 2026-10-31（1035 日样本外）
- T-bill 4% 年化，按日复利 (1.04)^(1/365)-1
- 组合：w·BTC + (1-w)·T-bill
- 再平衡：每日 / 每周 / 每月 / 每年（频率越低，成本越少）
- 再平衡成本：按换手额 12bp 单边（保守；实际 ETF/币交易可更低）

## 判据

不设「跑赢 T-bill」的显著性检验——配置的目的不是统计显著，
是在**可接受的回撤**下拿到高于 4% 的收益。看三个数：
年化、MDD、Calmar。用户自己权衡风险。
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

PANEL = Path(__file__).resolve().parents[2] / "_tmp" / "panel.npz"
TBILL_ANN = 0.04
OOS_START = "2024-01-01"
COST_BPS = 12.0


def ann(r: np.ndarray) -> float:
    return float(np.prod(1 + r) ** (365 / len(r)) - 1)


def mdd(r: np.ndarray) -> float:
    eq = np.cumprod(1 + r)
    return float((eq / np.maximum.accumulate(eq) - 1).min())


def sharpe(r: np.ndarray) -> float:
    return float((r.mean() * 365 - TBILL_ANN) / (r.std() * np.sqrt(365)))


def rebalance(r_btc: np.ndarray, r_tbill: float, w: float,
              freq: int, cost: float) -> np.ndarray:
    """freq=每多少日再平衡一次；freq=1 为每日。"""
    n = len(r_btc)
    vb, vt = 1.0 * w, 1.0 * (1 - w)
    out = np.empty(n)
    for t in range(n):
        vb *= (1 + r_btc[t])
        vt *= (1 + r_tbill)
        total = vb + vt
        if (t + 1) % freq == 0 or t == n - 1:
            target_b, target_t = total * w, total * (1 - w)
            turnover = abs(target_b - vb) + abs(target_t - vt)
            total *= (1 - turnover / total * cost)
            vb, vt = total * w, total * (1 - w)
        out[t] = (vb + vt) / (total if t == 0 else out_prev) - 1 if t == 0 else 0
        if t == 0:
            out_prev = vb + vt
        else:
            out[t] = (vb + vt) / out_prev - 1
            out_prev = vb + vt
    return out


def main() -> None:
    d = np.load(PANEL, allow_pickle=True)
    syms = list(d["symbols"])
    dates = [str(x) for x in d["dates"]]
    px = d["close"][:, syms.index("BTCUSDT")].astype(float)
    ret = np.diff(px) / px[:-1]
    dts = dates[1:]
    mask = np.array([x >= OOS_START for x in dts])
    rb = ret[mask]
    rt = (1 + TBILL_ANN) ** (1 / 365) - 1
    oos_dts = [x for x, m in zip(dts, mask) if m]

    print("=" * 84)
    print(f"T-bill {TBILL_ANN * 100:.0f}% 打底 + BTC 配置   样本外 "
          f"{oos_dts[0]} → {oos_dts[-1]}  共 {mask.sum()} 日")
    print("=" * 84)

    print(f"\n[单一资产]")
    print(f"  {'BTC 买入持有':<20} 年化 {ann(rb) * 100:+7.2f}%  "
          f"MDD {mdd(rb) * 100:7.2f}%  Calmar {ann(rb) / abs(mdd(rb)):5.2f}")
    print(f"  {'T-bill 4%':<20} 年化 {TBILL_ANN * 100:+7.2f}%  "
          f"MDD     0.00%  Calmar     —")

    print(f"\n[配置组合：每年再平衡，成本 {COST_BPS:.0f}bp 单边]")
    print(f"  {'BTC权重':>8} {'年化%':>9} {'超额pp':>9} {'MDD%':>9} "
          f"{'Calmar':>8} {'超额夏普':>9}")
    print("-" * 84)
    for w in (0.05, 0.10, 0.15, 0.20, 0.30, 0.50):
        r = rebalance(rb, rt, w, 252, COST_BPS / 1e4)
        a = ann(r)
        print(f"  {w * 100:>7.0f}% {a * 100:>+9.2f} "
              f"{(a - TBILL_ANN) * 100:>+9.2f} {mdd(r) * 100:>9.2f} "
              f"{a / abs(mdd(r)):>8.2f} {sharpe(r):>9.2f}")

    print(f"\n[10% BTC 的再平衡频率敏感性]")
    print(f"  {'频率':>10} {'年化%':>9} {'MDD%':>9} {'换手次数':>9}")
    print("-" * 84)
    for freq, tag in ((1, "每日"), (5, "每周"), (21, "每月"),
                      (63, "每季"), (252, "每年")):
        r = rebalance(rb, rt, 0.10, freq, COST_BPS / 1e4)
        turns = sum(1 for _ in range(len(rb) // freq))
        print(f"  {tag:>10} {ann(r) * 100:>+9.2f} {mdd(r) * 100:>9.2f} "
              f"{turns:>9}")

    print(f"\n[逐年：10% BTC / 年度再平衡]")
    yrs = np.array([x[:4] for x in oos_dts])
    r = rebalance(rb, rt, 0.10, 252, COST_BPS / 1e4)
    for y in sorted(set(yrs)):
        m = yrs == y
        print(f"  {y}  组合 {ann(r[m]) * 100:+7.2f}%   "
              f"BTC {ann(rb[m]) * 100:+7.2f}%   T-bill 4.00%")

    print("\n" + "=" * 84)
    print("这不是「策略」，是配置：不需要预测，只需要 BTC 不说归零。")
    print("代价是承担 BTC 的那部分波动；好处是收益不依赖任何被证伪的因子。")
    print("=" * 84)


if __name__ == "__main__":
    main()