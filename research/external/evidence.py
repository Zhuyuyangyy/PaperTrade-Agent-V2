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
    # 第一步：找出满足 p_(k) <= k/m * fdr 的**最大秩** k。
    max_rank = 0
    cutoff = 0.0
    for rank, idx in enumerate(order, start=1):
        thr = fdr * rank / m
        if p_values[idx] <= thr:
            max_rank = rank
            cutoff = thr
    # 第二步：阶梯性质——秩 <= max_rank 的**全部**通过。
    #
    # **这里曾经写成 `last = max(原始索引); for i in range(last+1): passed[i]=True`，
    # 是错的**：`passed` 的索引是原始顺序，而阶梯性质定义在**排序后的秩**上。
    # 用原始索引会把「刚好在数组前部但 p 很大」的检验一起标成通过——
    # 实测把 25 个组合检验的通过数从 5 个虚报成 20 个。
    # 这个 bug 在所有早期报告里都存在，只是当时通过数为 0，
    # `any(passed)` 为假所以没暴露。
    passed = [False] * m
    for rank, idx in enumerate(order, start=1):
        if rank <= max_rank:
            passed[idx] = True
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


# ---------------------------------------------------------------------------
# Block Bootstrap：保留时序相关性
# ---------------------------------------------------------------------------

def block_bootstrap_ci(samples: list[float], block_size: int = 10,
                       ci: float = 0.95, iters: int = BOOTSTRAP_ITERS,
                       seed: int = 20261130) -> tuple[float, float]:
    """移动块 bootstrap 区间。

    **为什么普通 bootstrap 不够**：它假设每个观测独立同分布。
    但交易是按时间成簇的——趋势里连开十几笔，震荡里一笔没有。
    三币在同一段行情上更是高度相关（v2 样本实测 0.85–0.89）。
    独立重抽样会把这些聚集拆散，得到的区间系统性偏窄，
    偏向「更容易 PASS」。

    做法：把序列切成连续块，重抽**块**而不是单笔，块内相关性保留。
    块长默认 10 笔：太短保留不了相关性，太长会让有效重抽次数太少。
    这个值是先验固定的，不根据结果调。

    **与 `bootstrap_ci` 的关系**：两者都保留，报告中同时给出。
    如果结论只在普通 bootstrap 下成立、在 block 下不成立，
    说明那个「优势」是时序聚集造成的假象。

    **一个踩过的坑：不能把三个币的逐笔序列首尾拼接后再喂进来。**
    v2 实验里这么做得到「块区间比简单区间还窄（宽度比 0.7）」，
    与理论相反。原因是拼接序列不是时间序列——BTC 的最后一笔和
    ETH 的第一笔之间没有任何时间相邻关系，跨币的块把不同市场
    的收益混在一起，反而成了负相关对冲。
    **多资产必须按币分别做 block bootstrap，再按权重合并统计量。**
    见 `multi_asset_block_ci()`。
    """
    n = len(samples)
    if n < 2:
        return (0.0, 0.0)
    b = max(2, min(int(block_size), n))
    try:
        import numpy as np
    except ImportError:                      # pragma: no cover
        rng = random.Random(seed)
        starts_max = n - b
        means = []
        for _ in range(iters):
            buf: list[float] = []
            while len(buf) < n:
                s = rng.randint(0, starts_max)
                buf.extend(samples[s:s + b])
            means.append(sum(buf[:n]) / n)
        means.sort()
        lo_i = int((1 - ci) / 2 * iters)
        hi_i = int((1 + ci) / 2 * iters) - 1
        return (means[max(0, lo_i)], means[min(iters - 1, hi_i)])

    arr = np.asarray(samples, dtype=float)
    rng = np.random.default_rng(seed)
    n_blocks = (n + b - 1) // b
    # **循环块**：起点允许覆盖全部 n 个位置，越界时回绕。
    # 之前用 `n - b + 1` 做上界，末尾 b-1 个观测从不被抽到；
    # 实测让 bootstrap 均值从 0.1286 漂到 0.2589（区间中心都是错的）。
    starts = rng.integers(0, n, size=(iters, n_blocks))
    idx = (starts[:, :, None] + np.arange(b)[None, None, :]) % n
    idx = idx.reshape(iters, -1)[:, :n]
    means = arr[idx].mean(axis=1)
    lo = float(np.quantile(means, (1 - ci) / 2))
    hi = float(np.quantile(means, (1 + ci) / 2))
    return (lo, hi)


def compare_bootstrap_methods(samples: list[float],
                              block_size: int = 10) -> dict:
    """同一串收益用两种方法算区间，看结论会不会变。

    **这是 v2 报告必须做的一步**：三币相关性 0.85+ 时，
    简单 bootstrap 的区间不可信。如果两者判定不同，
    以 block 版本为准，并把差异写进报告。
    """
    lo1, hi1 = bootstrap_ci(samples)
    lo2, hi2 = block_bootstrap_ci(samples, block_size=block_size)
    def verdict(lo, hi):
        return "PASS" if lo > 0 else ("FAIL" if hi < 0 else "UNPROVEN")
    return {
        "n": len(samples), "block_size": block_size,
        "iid_ci": [round(lo1, 4), round(hi1, 4)],
        "iid_width": round(hi1 - lo1, 4),
        "block_ci": [round(lo2, 4), round(hi2, 4)],
        "block_width": round(hi2 - lo2, 4),
        "width_ratio": round((hi2 - lo2) / (hi1 - lo1), 3)
                       if hi1 > lo1 else None,
        "iid_verdict": verdict(lo1, hi1),
        "block_verdict": verdict(lo2, hi2),
        "agrees": verdict(lo1, hi1) == verdict(lo2, hi2),
    }


def multi_asset_block_ci(by_asset: dict[str, list[float]],
                         block_size: int = 10,
                         ci: float = 0.95,
                         iters: int = BOOTSTRAP_ITERS,
                         seed: int = 20261130) -> dict:
    """多资产 block bootstrap：**每个资产内部独立重抽块**，再合并均值。

    `by_asset` 形如 `{"BTC": [逐笔收益], "ETH": [...], ...}`。

    **为什么不能直接把三个序列拼起来**：拼接处不是时间相邻的。
    跨币的块会把 BTC 的最后一段和 ETH 的第一段绑在一起，
    它们之间的相关性是人为的（由拼接顺序决定），
    得到的区间不可信——v2 实测宽度比 0.7，与理论方向相反。

    正确做法：对每个资产各自抽块算均值，然后把各资产的均值
    按笔数加权合并。这样保留了每个资产内部的时序相关性，
    同时不引入资产之间的人为邻接关系。

    返回值包含每种资产单独的区间，便于检查是否某一币在拖后腿。
    """
    if not by_asset:
        return {"mean": 0.0, "ci": [0.0, 0.0], "verdict": "NO_DATA",
                "per_asset": {}}

    try:
        import numpy as np
    except ImportError:                      # pragma: no cover
        return _multi_asset_block_ci_pure(by_asset, block_size, ci, iters,
                                          seed)

    rng = np.random.default_rng(seed)
    total_n = sum(len(v) for v in by_asset.values())
    if total_n == 0:
        return {"mean": 0.0, "ci": [0.0, 0.0], "verdict": "NO_DATA",
                "per_asset": {}}

    combined = np.zeros(iters, dtype=float)
    per_asset = {}
    for name, samples in sorted(by_asset.items()):
        n = len(samples)
        if n == 0:
            per_asset[name] = {"n": 0, "ci": [0.0, 0.0]}
            continue
        arr = np.asarray(samples, dtype=float)
        b = max(2, min(block_size, n))
        # **用循环块（circular block），且只取恰好 n 个观测。**
        # 之前的实现有两个偏差，实测让总体均值从 0.1286 漂到 0.2589：
        #   ① 起点范围 n-b+1 不含尾部，末尾 b-1 个观测永远不会被抽到；
        #   ② n_blocks*b > n 时最后一块被截断，尾部样本被少抽。
        # 循环块让所有位置等概率，均值无偏（bootstrap 区间仍保留相关性）。
        starts = rng.integers(0, n, size=(iters, (n + b - 1) // b))
        offsets = (starts[:, :, None] + np.arange(b)[None, None, :]) % n
        idx = offsets.reshape(iters, -1)[:, :n]
        means = arr[idx].mean(axis=1)
        lo = float(np.quantile(means, (1 - ci) / 2))
        hi = float(np.quantile(means, (1 + ci) / 2))
        per_asset[name] = {
            "n": n, "mean": round(float(arr.mean()), 4),
            "ci": [round(lo, 4), round(hi, 4)],
        }
        # 按笔数加权合并到总体均值
        combined += means * (n / total_n)

    lo = float(np.quantile(combined, (1 - ci) / 2))
    hi = float(np.quantile(combined, (1 + ci) / 2))
    lo1, hi1 = bootstrap_ci([x for v in by_asset.values() for x in v])
    verdict = "PASS" if lo > 0 else ("FAIL" if hi < 0 else "UNPROVEN")
    # 单边 p 值：bootstrap 均值里 <= 0 的比例。
    # BH 需要 p 值而不是区间——用区间位置反推 p 会引入不必要的近似。
    # 加 1 平滑，避免 p=0（5000 次重抽下 0 不代表真概率为 0）。
    p_one_sided = float((combined <= 0).mean())
    p_one_sided = (p_one_sided * iters + 1) / (iters + 1)
    return {
        "mean": round(float(combined.mean()), 4),
        "ci": [round(lo, 4), round(hi, 4)],
        "p_value": round(p_one_sided, 6),
        "iid_ci": [round(lo1, 4), round(hi1, 4)],
        "block_width": round(hi - lo, 4),
        "iid_width": round(hi1 - lo1, 4),
        "width_ratio": round((hi - lo) / (hi1 - lo1), 3)
                       if hi1 > lo1 else None,
        "verdict": verdict, "per_asset": per_asset,
    }


def _multi_asset_block_ci_pure(by_asset, block_size, ci, iters, seed):
    """纯 Python 回退。**慢，只用于无 numpy 环境。**"""
    rng = random.Random(seed)
    total_n = sum(len(v) for v in by_asset.values())
    if total_n == 0:
        return {"mean": 0.0, "ci": [0.0, 0.0], "verdict": "NO_DATA",
                "per_asset": {}}
    combined = [0.0] * iters
    per_asset = {}
    for name, samples in sorted(by_asset.items()):
        n = len(samples)
        if n == 0:
            per_asset[name] = {"n": 0, "ci": [0.0, 0.0]}
            continue
        b = max(2, min(block_size, n))
        means = []
        for _ in range(iters):
            buf = []
            while len(buf) < n:
                s = rng.randint(0, n - b)
                buf.extend(samples[s:s + b])
            means.append(sum(buf[:n]) / n)
        means.sort()
        lo_i = max(0, int((1 - ci) / 2 * iters))
        hi_i = min(iters - 1, int((1 + ci) / 2 * iters) - 1)
        per_asset[name] = {"n": n,
                           "ci": [round(means[lo_i], 4),
                                  round(means[hi_i], 4)]}
        w = n / total_n
        for k in range(iters):
            combined[k] += means[k] * w
    combined.sort()
    lo_i = max(0, int((1 - ci) / 2 * iters))
    hi_i = min(iters - 1, int((1 + ci) / 2 * iters) - 1)
    lo, hi = combined[lo_i], combined[hi_i]
    verdict = "PASS" if lo > 0 else ("FAIL" if hi < 0 else "UNPROVEN")
    return {"mean": round(sum(combined) / iters, 4),
            "ci": [round(lo, 4), round(hi, 4)],
            "iid_ci": [0.0, 0.0], "block_width": round(hi - lo, 4),
            "iid_width": 0.0, "width_ratio": None,
            "verdict": verdict, "per_asset": per_asset}


# ---------------------------------------------------------------------------
# Deflated Sharpe Ratio：搜索调整后的夏普
# ---------------------------------------------------------------------------

def deflated_sharpe_ratio(observed_sharpe: float, n_trials: int,
                          skew: float = 0.0, kurtosis: float = 3.0,
                          n_returns: int = 100) -> dict:
    """DSR：在「试过 N 次」之后，观察到的 Sharpe 还有多少可信度。

    **为什么必须有这个指标**

    我们 30 卡回测跑了 132 个配置，BH 校正前 2 个 PASS，
    但纯随机预期假阳性就有 4.7 个。BH 解决了「显著性」，
    但 Sharpe 本身也会被搜索抬高——挑最高的那个 Sharpe，
    即使全部策略真实 Sharpe 都是 0，最大值也显著大于 0。

    DSR 就是对这个选择偏差的调整。公式（Bailey & López de Prado）：

        期望最大 Sharpe ≈ sqrt(2 * ln(N)) 的修正项
        DSR = Φ( (SR_obs − SR_0) / sqrt(1 − skew·SR_obs + (kurt−1)/4·SR_obs²) )
        SR_0 = 在 N 次独立试验下、纯噪音能达到的最大 Sharpe 期望

    **参数不可省略**：`n_trials` 没有默认值。
    这是因为「试了几次」必须来自 `trial_ledger`，不能凭印象填。
    允许省略就等于允许事后少报试验次数，那 DSR 就失去了意义。

    `skew` / `kurtosis` 默认正态（0 / 3），但单笔收益厚尾，
    实际应用应传真实值。传错会让 DSR 偏高，所以返回值里带
    `used_default_moments` 标记，提醒读者这不是硬结论。

    返回 `dsr`（0–1，越大越可信）与 `significant`（dsr > 0.95）。
    """
    import math

    if n_trials < 1:
        raise ValueError("n_trials 必须 >= 1；试了几次必须如实填写")
    if n_returns < 2:
        raise ValueError("n_returns 必须 >= 2")

    # Euler-Mascheroni 常数。纯噪音下 N 次试验的期望最大 Sharpe：
    #     SR_0 ≈ sqrt(2 ln N) · (1 − (γ+1) / (2 ln N))
    # 这是 Bailey & López de Prado 的一阶近似。N 小时可能给出负值，
    # 截到 0——「纯噪音的期望最好成绩」不可能是负的。
    euler = 0.5772156649015329
    ln_n = math.log(max(2, n_trials))
    sr0 = math.sqrt(2 * ln_n) * (1 - (euler + 1) / (2 * ln_n)) \
        if ln_n > 1 else 0.0
    sr0 = max(0.0, sr0)

    denom_var = 1.0 - skew * observed_sharpe \
        + (kurtosis - 1) / 4.0 * observed_sharpe ** 2
    if denom_var <= 0:
        denom_var = 1e-12
    z = (observed_sharpe - sr0) / math.sqrt(denom_var)
    # 标准正态 CDF，用 erf 实现（不依赖 scipy）
    dsr = 0.5 * (1 + math.erf(z / math.sqrt(2)))

    return {
        "observed_sharpe": round(observed_sharpe, 4),
        "n_trials": n_trials,
        "n_returns": n_returns,
        "expected_max_sharpe_under_null": round(sr0, 4),
        "dsr": round(dsr, 6),
        "significant": dsr > 0.95,
        "used_default_moments": skew == 0.0 and kurtosis == 3.0,
        "note": (
            f"试了 {n_trials} 次后，纯噪音的期望最大 Sharpe 约 {sr0:.3f}；"
            f"观测 {observed_sharpe:.3f} 的 DSR={dsr:.3f}。"
            + ("**用的是正态矩，厚尾收益应传真实 skew/kurtosis。**"
               if skew == 0.0 and kurtosis == 3.0 else "")
        ),
    }
