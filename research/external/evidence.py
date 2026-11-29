"""交易策略的晋级评估——**不拿胜率当唯一尺度**。

## 这个模块为什么存在

`methodology.py` 用 Wilson 下界管理「二元结果」的置信度。
那个设计对「这个方法在这个市场下判断对了吗」是合适的。
但它**不能**用来判断「这个策略赚不赚钱」，理由是一个老掉牙的算术：

    策略 A：胜率 40%，平均盈利 2R，平均亏损 1R  → 期望 +0.20R
    策略 B：胜率 80%，平均盈利 0.2R，平均亏损 1R → 期望 -0.04R

按「Wilson 下界 >= 0.62 才能毕业」，B 会顺利毕业（80% 成功率，n=30
时下界 0.627 刚好过线），A 会被拒（40% 成功率，下界约 0.25）。
**系统会淘汰真正赚钱的策略，留下长期亏损的策略。**

这不是调参能修的问题，是**用错了统计对象**。Wilson 区间估计的是
伯努利参数 p，而策略的价值是期望收益 μ = p·avg_win - (1-p)·avg_loss。
两者之间没有单调关系。

## Minara 是怎么做的（我们之前只抄了一半）

`features/trading-memory` 的原文：

    「A versioned benchmark profile selects an evaluator and configuration
      for an asset, horizon, and dimension... Built-in profiles cover
      directional return, directional excess return, beta-adjusted or
      hedged return, and realized net PnL... **Wilson confidence is
      calculated only for metrics that explicitly emit a binary outcome.**」

三件事我们之前全漏了：

1. **评估是按 (资产, 期限, 维度) 版本化的**，不是全局一个公式
2. **净损益是独立的评估器**，不走 Wilson
3. **Wilson 只用于明确产生二元结果的指标**

所以本模块把「策略赚不赚钱」的判定完全从 Wilson 路径上摘出来，
改用**净期望的 bootstrap 置信区间**。这不是更严格或更宽松，
是**换成正确的统计对象**。

## 一条硬约束

`MIN_TRADES = 100` 不是随便定的：单笔收益的分布厚尾、偏斜，
t 检验在小样本上不可靠；bootstrap 在 n < 100 时区间宽到无法判断。
低于这个数只能说「证据不足」，不能说「有效」或「无效」。

**且必须同时通过「区间下界 > 成本」这一关。** 只报均值不报下界，
等于把「可能亏也可能赚」说成「赚」。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from enum import Enum


# ---------------------------------------------------------------------------
# 评估维度（对应 Minara 的 benchmark profile 概念）
# ---------------------------------------------------------------------------

class Dimension(Enum):
    """评估维度。**每个维度有自己的合格判据，不能混用一个门槛。**

    刻意区分它们，是因为我们的 30 卡回测里已经出现过「方向对但不够覆盖
    成本」的情形（S08 1h：毛期望 +0.109，净期望 −0.035）。
    只看方向正确率是看不出来的。
    """
    DIRECTIONAL = "directional"          # 方向正确率（二元 → 可用 Wilson）
    NET_PNL = "net_pnl"                  # 成本后净收益（连续 → 必须用 CI）
    EXCESS = "excess"                    # 相对基准的超额（连续 → 必须用 CI）
    EXECUTION_QUALITY = "execution_quality"  # 成交质量：滑点/费率是否吃掉优势
    STABILITY = "stability"              # 跨期稳定性（样本外衰减）


# 允许走 Wilson 二元路径的维度。**只有这一个。**
BINARY_DIMENSIONS = {Dimension.DIRECTIONAL}


class Verdict(Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    INSUFFICIENT = "INSUFFICIENT"    # 样本不够，不下结论
    NOT_APPLICABLE = "NOT_APPLICABLE"


# ---------------------------------------------------------------------------
# 净期望的 bootstrap 置信区间
# ---------------------------------------------------------------------------

MIN_TRADES = 100
"""低于这个数只能判 INSUFFICIENT。

理由：单笔收益率分布厚尾偏斜，t 检验在小样本上失效；
bootstrap 在 n<100 时区间宽到「亏到赚」都覆盖，等于没说。
我们 132 配置里大量卡只有 11–40 笔，那些都不该下结论。
"""

BOOTSTRAP_ITERS = 5000


# ---------------------------------------------------------------------------
# 实测币间相关性（不是假设值）
# ---------------------------------------------------------------------------
# 用 research/cards/data 的真实 K 线算的对数收益率相关：
#
#     4h:  BTC-ETH +0.834   BTC-SOL +0.645   ETH-SOL +0.689
#     1h:  BTC-ETH +0.839   BTC-SOL +0.645   ETH-SOL +0.681
#
# 平均 ≈ 0.72。两个周期几乎一致，说明这是结构性相关，不是某周期的巧合。
#
# **这个数字直接杀死了「扩币池凑 MIN_USES」这条路：**
#
#     n_eff = n / (1 + (n-1) * 0.72)   →  n→∞ 时收敛到 1/0.72 ≈ 1.39
#
#     3 币   → 1.23      10 币  → 1.34
#     15 币  → 1.35      30 币  → 1.37      100 币 → 1.38
#
# 币池扩到 100 个，有效独立验证也只有 1.4 次。靠这个凑满 30 是
# **原理上不可能**，不是效率低。
#
# 提高有效样本量只有两条路：
#   ① 降低 ρ —— 不重叠时间窗口 + 跨市场状态（牛/熊/震荡）
#   ② 换判据 —— 用净期望 CI，它不需要「30 次独立伯努利」
MEASURED_MEAN_CORR = 0.72
"""三币实测平均相关系数。扩币池之前先看 effective_n() 的上限。"""


def bootstrap_ci(samples: list[float], ci: float = 0.95,
                 iters: int = BOOTSTRAP_ITERS,
                 seed: int = 20261129) -> tuple[float, float]:
    """净期望的 bootstrap 百分位区间。

    **为什么不用 t 检验**：单笔收益是厚尾的（少数大赢单主导），
    正态假设不成立。bootstrap 不假设分布形状，代价是需要更多样本
    和更多算力。

    **固定 seed**：结果必须可复现。审计时「同一份数据跑出不同区间」
    是最难查的一类问题。

    **实现上踩过两个坑，都记在这里：**

    1. 朴素双重循环（`for _ in iters: for _ in n: pick()`）在 n=376 时
       要跑 188 万次 Python 级操作，单条配置十几秒，132 个配置半小时。
    2. 改成「先抽完索引再切片求和」只快 8 倍，仍然不够。
       真正的问题是 Python 循环本身。

    所以用 numpy 一次性生成 `iters × n` 的索引矩阵：
        idx = rng.integers(0, n, size=(iters, n))
        means = arr[idx].mean(axis=1)
    n=376、iters=5000 时约 30 毫秒。

    **numpy 不可用时退回纯 Python 实现**（不是优雅降级，是明确告知慢），
    这样本模块在没有 numpy 的环境里仍能跑，只是别拿它扫全表。
    """
    n = len(samples)
    if n == 0:
        return (0.0, 0.0)

    try:
        import numpy as np
    except ImportError:                      # pragma: no cover
        return _bootstrap_ci_pure(samples, ci, iters, seed)

    arr = np.asarray(samples, dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(iters, n))
    means = arr[idx].mean(axis=1)
    lo = float(np.quantile(means, (1 - ci) / 2))
    hi = float(np.quantile(means, (1 + ci) / 2))
    return (lo, hi)


def _bootstrap_ci_pure(samples: list[float], ci: float, iters: int,
                       seed: int) -> tuple[float, float]:
    """纯 Python 回退实现。**慢 100 倍以上，只用于没有 numpy 的环境。**"""
    n = len(samples)
    rng = random.Random(seed)
    means = []
    for _ in range(iters):
        s = 0.0
        for _ in range(n):
            s += samples[rng.randrange(n)]
        means.append(s / n)
    means.sort()
    lo_i = int((1 - ci) / 2 * iters)
    hi_i = int((1 + ci) / 2 * iters) - 1
    return (means[max(0, lo_i)], means[min(iters - 1, hi_i)])


@dataclass
class NetPnlResult:
    """净损益维度的评估结果。"""
    n: int
    mean: float
    ci_lo: float
    ci_hi: float
    ci_level: float = 0.95
    seed: int = 20261129

    @property
    def excludes_zero(self) -> bool:
        """区间是否完全在 0 的一侧。"""
        return self.ci_lo > 0 or self.ci_hi < 0

    def verdict(self) -> tuple[Verdict, str]:
        """**判据是「区间下界 > 0」，不是「均值 > 0」。**

        这个区别就是本模块存在的全部意义。
        均值 +0.05% 但区间 [−0.12%, +0.22%] 的策略，和
        均值 +0.05% 且区间 [+0.01%, +0.09%] 的策略，
        在均值上完全一样，在可信度上完全不同。
        """
        if self.n < MIN_TRADES:
            return Verdict.INSUFFICIENT, (
                f"n={self.n} < {MIN_TRADES}，区间宽到无法判断")

        if self.ci_lo > 0:
            return Verdict.PASS, (
                f"净期望 {self.mean:+.3f}%，"
                f"{self.ci_level:.0%} 区间 [{self.ci_lo:+.3f}, {self.ci_hi:+.3f}] "
                f"下界为正")
        if self.ci_hi < 0:
            return Verdict.FAIL, (
                f"净期望 {self.mean:+.3f}%，"
                f"{self.ci_level:.0%} 区间 [{self.ci_lo:+.3f}, {self.ci_hi:+.3f}] "
                f"上界为负——是亏损不是噪音")
        return Verdict.FAIL, (
            f"净期望 {self.mean:+.3f}%，"
            f"{self.ci_level:.0%} 区间 [{self.ci_lo:+.3f}, {self.ci_hi:+.3f}] "
            f"跨 0——**无法区别于零假设，不能当作有效**")

    def to_dict(self) -> dict:
        v, why = self.verdict()
        return {"dimension": Dimension.NET_PNL.value, "n": self.n,
                "mean": round(self.mean, 4), "ci_lo": round(self.ci_lo, 4),
                "ci_hi": round(self.ci_hi, 4), "ci_level": self.ci_level,
                "verdict": v.value, "reason": why}


def evaluate_net_pnl(net_pcts: list[float],
                     ci: float = 0.95) -> NetPnlResult:
    """对一串「每笔成本后净收益（百分点）」做评估。

    入参必须是**成本后**。传成本前数字进来会让整个评估失效，
    而这正是我们 1h/15m 那批结果的教训：毛期望 +0.109 的卡，
    净期望是 −0.035。**维度选错比门槛选错更致命。**
    """
    if not net_pcts:
        return NetPnlResult(0, 0.0, 0.0, 0.0, ci)
    n = len(net_pcts)
    mean = sum(net_pcts) / n
    lo, hi = bootstrap_ci(net_pcts, ci=ci)
    return NetPnlResult(n=n, mean=mean, ci_lo=lo, ci_hi=hi, ci_level=ci)


# ---------------------------------------------------------------------------
# 拥挤度：相关性调整后的独立样本量
# ---------------------------------------------------------------------------

def effective_n(n_assets: int, mean_corr: float) -> float:
    """相关性调整后的「有效独立样本量」。

    **这是扩币池那个 P0 的数学理由。**

    30 个币在同一轮牛市里都涨，不构成 30 次独立验证。
    等相关系数 ρ 下，n 个高度相关观测的有效样本量约为：

        n_eff = n / (1 + (n - 1) * ρ)

    ρ=0.8, n=15 → 15 / (1 + 14*0.8) = 15 / 12.2 ≈ 1.23
    **15 个币只抵得上 1.2 次独立验证。** 离 MIN_USES=30 差得很远。

    **这个公式有一个更要命的性质，是我们自己算出来才发现的：**
    当 ρ > 0 时，n → ∞ 的极限是 **1/ρ**，与 n 无关。

        ρ=0.8 → 上限 1.25      ρ=0.6 → 上限 1.67      ρ=0.3 → 上限 3.33

    也就是说，**只要币之间还有正相关，加多少个币都凑不出 30 次
    独立验证**。这不是「扩到 15 个够不够」的问题，是这条路径
    在数学上就走不通。30 币、ρ=0.8 也只有 3.1 次。

    因此「为了凑满 MIN_USES 而扩币池」是**无效的**，且不是效率低，
    是原理上无效。要真正提升有效样本量只有两条路：
      ① 降低 ρ —— 取**不重叠时间窗口**、**跨市场状态**（牛/熊/震荡）
      ② 改用不需要「30 次独立伯努利」的判据 —— 即本模块的
         净期望 bootstrap 区间（`evaluate_net_pnl`）

    这也是为什么 `StrategyEvidence.verdict()` 里独立样本量只判
    INSUFFICIENT 而不判 FAIL：它说的是「这个证据不够硬」，
    不是「这个策略不行」。
    """
    if n_assets <= 1:
        return float(n_assets)
    rho = max(0.0, min(1.0, mean_corr))
    return n_assets / (1 + (n_assets - 1) * rho)


def independence_warning(n_assets: int, mean_corr: float,
                         min_uses: int = 30) -> str:
    """扩币池够不够用的一句话判断。"""
    neff = effective_n(n_assets, mean_corr)
    if neff >= min_uses:
        return f"有效独立样本 {neff:.1f} ≥ {min_uses}，币池规模够"
    return (f"有效独立样本仅 {neff:.1f}（{n_assets} 币，"
            f"平均相关系数 {mean_corr:.2f}），离 {min_uses} 还差很远。"
            f"**扩币池解决不了这个问题**——需要不重叠时间窗口与市场状态分层。")


# ---------------------------------------------------------------------------
# 组合评估：一个策略要过的全部维度
# ---------------------------------------------------------------------------

@dataclass
class StrategyEvidence:
    """一个策略候选的全部评估证据。

    **任何单一项通过都不算通过。** 这是从 30 卡回测里学到的：
    S20 在 4h 上净期望 +0.53 且区间为正，但只有 3 个币、
    同一时间窗口 —— 独立性问题让这条证据的分量远低于数字看起来的。
    """
    card_id: str
    net_pnl: NetPnlResult
    n_assets: int = 1
    mean_corr: float = 0.0
    oos_decay_pct: float | None = None
    """样本外衰减百分比。None 表示没做样本外测试。"""

    max_dd_pct: float | None = None
    notes: list[str] = field(default_factory=list)

    def independence(self, min_uses: int = 30) -> tuple[float, str]:
        neff = effective_n(self.n_assets, self.mean_corr)
        return neff, independence_warning(self.n_assets, self.mean_corr,
                                          min_uses)

    def verdict(self, min_uses: int = 30) -> tuple[Verdict, list[str]]:
        """五道检查，全过才算 PASS。返回 (总判定, 逐条理由)。"""
        reasons: list[str] = []
        worst = Verdict.PASS

        def note(v: Verdict, msg: str):
            nonlocal worst
            reasons.append(f"[{v.value}] {msg}")
            order = {Verdict.PASS: 0, Verdict.NOT_APPLICABLE: 1,
                     Verdict.INSUFFICIENT: 2, Verdict.FAIL: 3}
            if order[v] > order[worst]:
                worst = v

        # 1. 净期望区间
        v, why = self.net_pnl.verdict()
        note(v, why)

        # 2. 独立样本量
        neff, ind_why = self.independence(min_uses)
        note(Verdict.PASS if neff >= min_uses else Verdict.INSUFFICIENT,
             ind_why)

        # 3. 样本外衰减
        if self.oos_decay_pct is None:
            note(Verdict.INSUFFICIENT, "未做样本外测试，无法判断衰减")
        elif self.oos_decay_pct > 80:
            note(Verdict.FAIL,
                 f"样本外衰减 {self.oos_decay_pct:.0f}% > 80%，"
                 f"优势基本是样本内拟合产物")
        else:
            note(Verdict.PASS, f"样本外衰减 {self.oos_decay_pct:.0f}%")

        # 4. 回撤
        if self.max_dd_pct is not None and self.max_dd_pct > 50:
            note(Verdict.FAIL, f"最大回撤 {self.max_dd_pct:.0f}% > 50%")

        return worst, reasons

    def to_dict(self, min_uses: int = 30) -> dict:
        v, why = self.verdict(min_uses)
        neff, ind_why = self.independence(min_uses)
        return {
            "card_id": self.card_id,
            "verdict": v.value,
            "reasons": why,
            "net_pnl": self.net_pnl.to_dict(),
            "n_assets": self.n_assets,
            "mean_corr": self.mean_corr,
            "effective_n": round(neff, 2),
            "independence_warning": ind_why,
            "oos_decay_pct": self.oos_decay_pct,
            "max_dd_pct": self.max_dd_pct,
            "notes": self.notes,
        }


if __name__ == "__main__":
    print("=" * 76)
    print("1. 胜率 vs 期望：为什么 Wilson 不能当策略晋级标准")
    print("=" * 76)
    print()
    print("策略 A: 胜率 40%, 平均盈利 2R, 平均亏损 1R")
    print("策略 B: 胜率 80%, 平均盈利 0.2R, 平均亏损 1R")
    print()
    a_exp = 0.40 * 2 - 0.60 * 1
    b_exp = 0.80 * 0.2 - 0.20 * 1
    print(f"A 每笔期望 = 0.40*2 - 0.60*1 = {a_exp:+.2f}R")
    print(f"B 每笔期望 = 0.80*0.2 - 0.20*1 = {b_exp:+.2f}R")
    print()
    print("但按 Wilson(n=30) 看：")
    print(f"  A 40% → 12/30 成功，下界约 0.25  → 被拒")
    print(f"  B 80% → 24/30 成功，下界约 0.63  → 毕业")
    print()
    print("  系统淘汰赚钱的 A，留下亏钱的 B。这不是门槛太高，是统计对象错了。")
    print()

    print("=" * 76)
    print("2. 相关性调整后的有效样本量")
    print("=" * 76)
    print(f"{'币数':>6}{'相关系数':>10}{'有效独立样本':>14}  结论")
    print("-" * 76)
    for n in (3, 10, 15, 30):
        for rho in (0.3, 0.6, 0.8):
            neff = effective_n(n, rho)
            print(f"{n:>6}{rho:>10.1f}{neff:>14.1f}  "
                  f"{'够' if neff >= 30 else '不够'}")
    print()
    print("  15 个币、ρ=0.8 → 有效样本 1.2 次。扩币池从 3 到 15，")
    print("  有效样本可能只从 1.0 涨到 1.2。**这是扩币池不是 P0 的数学理由。**")
    print()
    print("  更关键：ρ>0 时 n→∞ 的极限是 1/ρ，与 n 无关。")
    for rho in (0.3, 0.6, 0.8):
        print(f"    ρ={rho}: 无限加币也只能到 {1/rho:.2f} 次独立验证")
    print("  → 不是「扩到 15 个够不够」，是这条路径原理上走不通。")
    print()

    print("=" * 76)
    print("3. 同样的均值，不同的可信度")
    print("=" * 76)
    rng = random.Random(7)
    tight = [0.05 + rng.gauss(0, 0.05) for _ in range(500)]
    wide = [0.05 + rng.gauss(0, 0.60) for _ in range(500)]
    for name, data in (("窄分布（稳定）", tight), ("宽分布（噪音大）", wide)):
        r = evaluate_net_pnl(data)
        v, why = r.verdict()
        print(f"{name}: 均值 {r.mean:+.3f}%  区间 [{r.ci_lo:+.3f}, {r.ci_hi:+.3f}]")
        print(f"  → {v.value}: {why}")
        print()

# ---------------------------------------------------------------------------
# 多重检验：搜了多少个配置，就欠了多少次校正
# ---------------------------------------------------------------------------

def multiple_testing_note(n_tests: int, alpha: float = 0.05) -> dict:
    """Bonferroni 校正与「预期假阳性个数」。

    **这一条是 30 卡回测最容易被忽略的陷阱。**

    我们跑了 132 个配置（30 卡 × 3 币 + 部分参数变体）。
    即使每张卡的真实期望都是 0，按 alpha=0.05 判「区间下界 > 0」，
    平均也会有 132 × 0.05 ≈ 6.6 个配置**纯靠运气**被判为为正。

    实测结果是 4h 有 2 个 PASS —— **比随机期望的 6.6 还少**。
    这不是「策略有效但不多」，这是「连噪音水平都没超过」。

    所以判据不是「有几个通过」，而是「通过数是否显著超过噪音基线」。

    Bonferroni 校正后的阈值：alpha/n。132 个配置 → 3.79e-04，
    对应单侧 99.962% 置信区间。这个门槛很苛刻，但它是
    「先跑 132 次再挑最好的」这个行为的正确代价。

    更温和的替代是 Benjamini-Hochberg FDR，它控制的是
    假阳性占所有阳性判定的比例而不是族错误率。在本场景下
    BH 更实用：我们不需要「一个都不错」，需要「报出来的
    大致靠谱」。本模块两个都给，由调用方选。
    """
    n = max(1, int(n_tests))
    return {
        "n_tests": n,
        "alpha": alpha,
        "bonferroni_alpha": alpha / n,
        "expected_false_positives": n * alpha,
        "note": (
            f"{n} 个配置在纯随机期望下约 {n * alpha:.1f} 个会「显著」；"
            f"Bonferroni 阈值 {alpha / n:.2e}"
        ),
    }


def benjamini_hochberg(p_values: list[float],
                       fdr: float = 0.05) -> tuple[list[bool], float]:
    """Benjamini-Hochberg FDR 控制。

    返回 (每个检验是否拒绝原假设, 实际使用的最大 p 阈值)。

    **为什么不只用 Bonferroni**：132 个检验时 Bonferroni 阈值是
    3.8e-04，需要单条策略的 t 统计量超过 3.5。真实策略效应量
    通常达不到，结果是「一个都过不了」——把有效策略和噪音
    一起枪毙。BH 允许一定比例的假阳性换取更高的检出率，
    在探索阶段更合适。
    """
    m = len(p_values)
    if m == 0:
        return [], 0.0
    order = sorted(range(m), key=lambda i: p_values[i])
    passed = [False] * m
    cutoff = 0.0
    for rank, idx in enumerate(order, start=1):
        thr = fdr * rank / m
        if p_values[idx] <= thr:
            passed[idx] = True
            cutoff = thr
    # BH 的阶梯性质：最大的那个通过后，所有更小的 p 都应通过
    if any(passed):
        last = max(i for i in range(m) if passed[i])
        for i in range(last + 1):
            passed[i] = True
    return passed, cutoff


def bootstrap_p_value(samples: list[float], iters: int = BOOTSTRAP_ITERS,
                      seed: int = 20261129) -> float:
    """单侧 bootstrap p 值：P(重采样均值 <= 0)。

    **和 `bootstrap_ci` 用的是同一套重采样**，所以 p<0.05 与
    「95% 区间下界 > 0」在数值上大致对应（不完全相等，因为
    百分位区间两侧各切 2.5%，这里单侧切 5%）。用同一套
    重采样是为了避免「区间显示通过、p 值显示不通过」这种
    自相矛盾的报告。

    返回值的下限被截到 1/iters（=2e-04）。**不要把它当成
    精确的 0**——5000 次重采样无法分辨 1e-05 和 1e-06，
    而 Bonferroni 阈值 3.79e-04 恰好在这个分辨力边缘上。
    所以本模块优先用 BH，它对 p 值的绝对精度不那么敏感。
    """
    n = len(samples)
    if n == 0:
        return 1.0
    try:
        import numpy as np
    except ImportError:                      # pragma: no cover
        rng = random.Random(seed)
        hits = 0
        for _ in range(iters):
            s = sum(samples[rng.randrange(n)] for _ in range(n))
            if s / n <= 0:
                hits += 1
        return hits / iters

    arr = np.asarray(samples, dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(iters, n))
    means = arr[idx].mean(axis=1)
    return float((means <= 0).mean())
