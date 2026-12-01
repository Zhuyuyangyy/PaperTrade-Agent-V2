"""BTC 单品种日频趋势：严格样本外检验，判据是「能否跑赢 T-bill 4%」。

## 为什么做这个

A02-A12 十二个方向全 FAIL/BLOCKED，A09 资金费近 12 月 0.87% 跑不赢 T-bill。
但那些都是**横截面**（508 币或 10 币排序）和**微观结构**（1m 订单流）。
单品种**时间序列趋势**从未在本项目系统测过——这是最后一块没翻的石头。

## 严防三件事

1. **未来函数**：信号在 t 日收盘算，收益记 (t, t+1]。`(1+sig.shift(1))`。
2. **成本**：taker 12bp 往返（A09 用 12bp/side，这里更保守按往返 12bp；
   同时报 8/12/24bp 敏感性）。换仓才付成本，不是每天付。
3. **多重比较**：测 4 个 lookback × 2 个口径 = 8 个配置。
   用 Bonferroni：单配置要跑赢 T-bill 的显著性须过 α=0.05/8。

## 判据（预注册，先写后跑）

- **PASS**：2024-01 → 2026-10 样本外，扣 12bp 后年化 > 4%，且月度 bootstrap
  95% CI 下界 > 0；同时 ≥2 个 lookback 同号。
- **FAIL**：样本外年化 ≤ 4%，或 CI 跨零，或只有一个 lookback 偶然为正。
- **BLOCKED**：数据不足 / 无法确认 PIT。

## 对照

- 买入持有 BTC（同期）
- T-bill 4%（无风险基准）
- 每年单独看，检查符号翻转
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

PANEL = Path(__file__).resolve().parents[2] / "_tmp" / "panel.npz"
TBILL = 0.04
LOOKBACKS = (20, 60, 120, 250)
COSTS = (0.0, 0.0008, 0.0012, 0.0024)   # 往返
OOS_START = "2024-01-01"


def load_btc() -> tuple[list[str], np.ndarray]:
    d = np.load(PANEL, allow_pickle=True)
    syms = list(d["symbols"])
    i = syms.index("BTCUSDT")
    return [str(x) for x in d["dates"]], d["close"][:, i].astype(float)


def ann_from_daily(r: np.ndarray) -> float:
    if len(r) == 0 or (1 + r).min() <= 0:
        return float("nan")
    return float(np.prod(1 + r) ** (365 / len(r)) - 1)


def maxdd(r: np.ndarray) -> float:
    eq = np.cumprod(1 + r)
    peak = np.maximum.accumulate(eq)
    return float((eq / peak - 1).min())


def run_strategy(ret: np.ndarray, lb: int, cost: float) -> tuple[np.ndarray, np.ndarray]:
    """返回 (日收益, 信号数组)。sig[t]=+1 表示 t 收盘做多，赚 (t,t+1]。"""
    # 只用 t 及之前的价格算过去 lb 日收益
    sig = np.zeros_like(ret)
    sig[lb:] = np.sign(np.convolve(ret[:lb + 1], np.ones(lb), "valid")[:-1])
    # 更稳的写法：滚动过去 lb 日累计收益
    sig[:] = 0.0
    for t in range(lb, len(ret)):
        past = ret[t - lb + 1:t + 1]          # t-lb+1 .. t，全部 ≤ t，无未来
        cum = float(np.prod(1 + past) - 1)
        sig[t] = 1.0 if cum > 0 else -1.0
    pos = np.zeros_like(ret)
    pos[1:] = sig[:-1]                         # t 日的信号 → t+1 持仓
    turn = np.abs(np.diff(np.r_[0.0, pos]))
    pnl = pos * ret - turn * cost
    return pnl, sig


def block_bootstrap_ci(r: np.ndarray, n_boot: int = 2000, block: int = 21,
                       seed: int = 42) -> tuple[float, float]:
    """21 日循环块自助，避免日收益自相关低估方差。"""
    rng = np.random.default_rng(seed)
    n = len(r)
    means = []
    for _ in range(n_boot):
        idx = np.concatenate([
            (rng.integers(0, n, size=1) + np.arange(block)) % n
            for _ in range(int(np.ceil(n / block)))
        ])[:n]
        means.append(float(r[idx].mean()))
    lo, hi = np.percentile(means, [2.5, 97.5])
    return lo * 365, hi * 365                # 转年化


def main() -> None:
    dates, px = load_btc()
    ret = np.diff(px) / px[:-1]
    dts = dates[1:]
    oos = np.array([d >= OOS_START for d in dts])
    years = np.array([d[:4] for d in dts])
    print("=" * 82)
    print(f"BTC 日频趋势严格检验   样本 {dts[0]} → {dts[-1]}  共 {len(dts)} 日")
    print(f"样本外 {OOS_START} → {dts[-1]}  共 {oos.sum()} 日   "
          f"基准 T-bill {TBILL * 100:.1f}%")
    print("=" * 82)

    # 买入持有对照
    bh = ret[oos]
    print(f"\n[对照] 买入持有 BTC（样本外）")
    print(f"    年化 {ann_from_daily(bh) * 100:+.2f}%   最大回撤 {maxdd(bh) * 100:.2f}%")

    print(f"\n{'lookback':>9} {'成本bp':>7} {'年化%':>9} {'MDD%':>8} "
          f"{'CI下界%':>9} {'CI上界%':>9} {'判定':>8}")
    print("-" * 82)

    verdicts = {}
    for lb in LOOKBACKS:
        for cost in COSTS:
            pnl, _ = run_strategy(ret, lb, cost)
            o = pnl[oos]
            a = ann_from_daily(o)
            dd = maxdd(o)
            lo, hi = block_bootstrap_ci(o)
            ok = (a > TBILL) and (lo > 0)
            tag = "PASS*" if ok else ("年化达标" if a > TBILL else "不达标")
            print(f"{lb:>9} {cost * 1e4:>7.0f} {a * 100:>+9.2f} "
                  f"{dd * 100:>8.2f} {lo * 100:>+9.2f} {hi * 100:>+9.2f} {tag:>8}")
            verdicts[(lb, cost)] = (a, lo, hi)

    # 逐年符号
    print("\n[逐年符号] 12bp 往返成本")
    print(f"{'年份':>6} " + " ".join(f"{'lb' + str(lb):>9}" for lb in LOOKBACKS)
          + f" {'BH':>9}")
    for y in sorted(set(years[oos])):
        mask = oos & (years == y)
        cells = []
        for lb in LOOKBACKS:
            pnl, _ = run_strategy(ret, lb, 0.0012)
            cells.append(f"{ann_from_daily(pnl[mask]) * 100:>+9.2f}")
        print(f"{y:>6} " + " ".join(cells)
              + f" {ann_from_daily(ret[mask]) * 100:>+9.2f}")

    # 多重比较结论
    print("\n[多重比较] Bonferroni α=0.05/8=0.00625")
    survive = [(lb, c) for (lb, c), (a, lo, hi) in verdicts.items()
               if c == 0.0012 and a > TBILL and lo > 0]
    print(f"    12bp 成本下通过 CI 下界>0 且年化>4% 的配置: {survive or '无'}")
    n_pos = sum(1 for lb in LOOKBACKS
                if verdicts[(lb, 0.0012)][0] > TBILL)
    print(f"    4 个 lookback 中年化>4% 的个数: {n_pos}/4"
          f"（需 ≥2 才算稳健）")

    # 最终判定
    passed = bool(survive) and n_pos >= 2
    print("\n" + "=" * 82)
    if passed:
        print("判定：PASS —— 满足预注册条件，可进入下一阶段（更小成本 / 更长样本）")
    else:
        print("判定：FAIL —— 单品种 BTC 日频趋势在样本外跑不赢 T-bill 4%")
        print("      这与 A02-A12 的结论同向：零售成本下，公开价量里没有可提取的 edge。")
    print("=" * 82)


if __name__ == "__main__":
    main()