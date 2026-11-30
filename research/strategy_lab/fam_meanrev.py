"""均值回归策略族。

## 这一族赚的是什么钱

均值回归的收益来源不是「价格会涨」，而是**短期过度反应的回补**：一笔大额
市价单、一次清算瀑布、一段情绪化的追涨杀跌，会把价格推离它的短期中枢，
随后流动性提供者收取这份「纠偏」的报酬。它赚的是噪声交易者的亏损，属于
做市/流动性供给的收益，而不是资产本身的 beta。

所以它和 TSMOM 在结构上互为镜像：趋势族赚「延续」，回归族赚「反转」。
同一段历史上两者不可能同时显著为正，这也是为什么这一族必须单独做 BH，
而不是混进趋势族的池子里自我安慰。

## 加密货币里它为什么可能不成立

1. **趋势性太强。** 2020 之后现货 ETF、机构资金进场，单边行情变长，
   逆势开仓会被趋势反复碾压。
2. **尾部风险不对称。** 趋势策略的最坏情况是「错过」，均值回归的最坏情况
   是「归零」——LUNA、FTT 这类标的不会回归，会一路跌到退市。日线上看是
   一笔 -99% 的持仓，任何「平均每笔 +0.3%」都会被它抹平。
3. **手续费吃掉薄利。** 均值回归单笔盈利空间本就窄（1~3%），日线级别
   双边 8bp 的成本相对收益占比很高，换手越频繁越吃亏。

这三点写在这里不是为了先给结论，而是为了让结果可解释：如果这一族跑出来
是负的，上面就是原因清单；如果跑出来是正的，必须先排除「样本期恰好是
震荡市」这一条。

## 时点语义

与 `research/tsmom/signals.py` 完全一致：`pos[i]` 在 bar i 收盘时决定，
引擎在 bar i+1 开盘成交。`pos[i]` 只依赖 `closes[:i+1]`，结构上不可能前视——
所有滚动窗口都以 i 为右端点，没有任何下标大于 i 的项。

## 刻意没做的事

- **没有仓位缩放。** 引擎每笔等权，真正的「按偏离程度加仓」表达不出来，
  硬塞一个 0/1 之外的整数只会污染口径。
- **没有用 ADX 做状态判断。** 策略契约只给 `closes`，ADX 需要 high/low，
  在函数签名里拿不到。用长均线斜率是同等信息量下唯一诚实的近似，
  而且参数更少（一个阈值），过拟合空间更小。
"""

from __future__ import annotations

import statistics
import sys
from pathlib import Path

# 与 core.py 相同的路径约定：既能被 `run_lab.py` 以包形式导入，
# 也能被 `python -c` 直接导入做冒烟验证。
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from core import FamilySpec  # noqa: E402

FAMILY = "meanrev"

# 只取 5 个流动性最好、历史最长的现货对。加小币会让「平均每笔收益」被
# 一两个流动性坑污染，而这一族本来就靠薄利累积，经不起脏数据。
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"]

# 起点对齐到 SOL 上市后不久：跨币比较必须是同一段历史，
# 否则「BTC 从 2017 年算」会把 2018 熊市和 2021 牛市混进不同币的样本。
START = "2020-09-01"
END = "2026-11-26"


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------

def _mean_sd(win: list[float]) -> tuple[float, float]:
    """滚动均值与**总体**标准差。

    用 pstdev 而不是 stdev：z-score 在这里是「当前价相对这 N 根价格分布
    的位置」，不是对某个更大母体的估计。两者只差一个 sqrt(n/(n-1)) 的
    常数，不影响符号与单调性，但口径要写死，免得别人重算时对不上。
    """
    return statistics.fmean(win), statistics.pstdev(win)


def _trending(closes: list[float], i: int, ma_len: int,
              slope_lb: int, slope_thr: float) -> bool:
    """长均线在 slope_lb 根内的相对变化是否超过阈值（= 趋势明显）。

    为什么用均线斜率而不是「价格在均线上/下方」：后者只能区分多空方向，
    而均值回归怕的是「任何方向的持续单边」，包括阴跌。斜率的绝对值才是
    真正的「趋势强度」代理。用两条均线相减而不是线性回归斜率，是因为
    前者对单根异常 K 线更钝，不会因为一根插针就翻转状态。
    """
    need = ma_len + slope_lb - 1
    if i < need:
        return True                      # 数据不足时按「趋势」处理 → 空仓
    now = statistics.fmean(closes[i - ma_len + 1: i + 1])
    prev = statistics.fmean(closes[i - ma_len - slope_lb + 1: i - slope_lb + 1])
    if prev <= 0:
        return True
    return abs(now / prev - 1.0) > slope_thr


def _apply_gate(closes: list[float], base: list[int], ma: int,
                slope_lb: int, slope_thr: float) -> list[int]:
    """把基础仓位乘上「只在震荡市开仓」的门。

    强制空仓发生在趋势判定成立的那一根收盘，引擎按收盘价平掉旧仓，
    没有额外滑点假设——这是保守的，因为真实情况往往更差（趋势中反手
    需要吃穿价差）。
    """
    pos = [0] * len(base)
    for i, p in enumerate(base):
        if p and not _trending(closes, i, ma, slope_lb, slope_thr):
            pos[i] = p
    return pos


# --------------------------------------------------------------------------
# 1) 滚动 z-score
# --------------------------------------------------------------------------

def positions_zscore(closes: list[float], window: int,
                     entry_z: float, exit_z: float) -> list[int]:
    """滚动 z-score：(close - MA) / SD，越界反向开仓，回中平仓。

    经济机制：把「价格相对自身近期分布的位置」标准化，极端分位对应
    短期供需失衡（清算、追单、情绪），失衡回补时获利。除以标准差这一步
    是关键——它让同一组阈值能同时适配 BTC 的低波动年份和 SOL 的高波动
    年份，否则阈值就变成了「波动率水平的代理」，会隐式地在高波动期
    疯狂开仓。

    失效条件：
      * 单边趋势 —— z 长期停在同侧，策略不断逆势加仓；
      * 波动率结构性跳变 —— 分母突变会让阈值失去意义（例如从 2% 日波
        动切到 8%，同样的 2.0 sigma 是完全不同的价格距离）；
      * 基本面归零 —— 价格不再回归任何中枢。

    用滞回（entry_z > exit_z）而不是「越界进、回零出」：后者会让持仓在
    阈值附近被反复触发，换手率翻倍，而日线级别的成本足以吃掉全部毛利。
    """
    n = len(closes)
    pos = [0] * n
    cur = 0
    for i in range(window - 1, n):
        mu, sd = _mean_sd(closes[i - window + 1: i + 1])
        if sd <= 0:                      # 价格完全不动：z 无定义，强制空仓
            cur = 0
            pos[i] = 0
            continue
        z = (closes[i] - mu) / sd
        if cur == 0:
            if z <= -entry_z:
                cur = 1                  # 跌得太狠 → 赌回归，做多
            elif z >= entry_z:
                cur = -1                 # 涨得太猛 → 赌回归，做空
        elif cur > 0:
            if z >= -exit_z:             # 回到中枢附近就撤，不贪最后一段
                cur = 0
        else:
            if z <= exit_z:
                cur = 0
        pos[i] = cur
    return pos


# --------------------------------------------------------------------------
# 2) 相对 EMA 的偏离百分比
# --------------------------------------------------------------------------

def positions_ema_dev(closes: list[float], span: int,
                      entry_pct: float) -> list[int]:
    """收盘价相对 EMA 的偏离百分比，超阈值反向开仓，回到 0 附近平仓。

    与 z-score 的区别：这里的分母是**价格本身**而不是滚动波动率，所以
    阈值是「涨跌了几个百分点」这种可直接读懂的量。EMA 对近期赋予更高权重，
    中枢跟着价格走，因此它比 SMA 更不容易在慢趋势里长期停在同侧——
    代价是它也会被趋势「拖着走」，极端偏离反而更少出现。

    构造上 EMA 是递推的，`ema_i` 只用到 `closes[:i+1]`，天然无前视。
    前 span 根不交易：种子价格是 `closes[0]`，那段时间的 EMA 还没收敛，
    用它算出的偏离是纯粹的初始化噪声。

    失效条件：趋势突破（EMA 追不上加速段）、span 与行情周期长度错配
    （span 太短 → 偏离频繁触发，等于高频逆势；span 太长 → 一年只开几次，
    样本量根本不够做统计推断）。
    """
    n = len(closes)
    if n == 0:
        return []
    alpha = 2.0 / (span + 1.0)
    ema = closes[0]
    pos = [0] * n
    cur = 0
    # 平仓阈值取入场阈值的 1/4：偏离回归到「几乎贴住均线」才走，
    # 这样一笔持仓能吃到大半个回归幅度，覆盖双边 8bp 成本。
    exit_pct = entry_pct * 0.25
    for i in range(n):
        if i > 0:
            ema = alpha * closes[i] + (1.0 - alpha) * ema
        if i < span or ema <= 0:
            pos[i] = 0
            continue
        dev = closes[i] / ema - 1.0
        if cur == 0:
            if dev <= -entry_pct:
                cur = 1
            elif dev >= entry_pct:
                cur = -1
        elif cur > 0:
            if dev >= -exit_pct:
                cur = 0
        else:
            if dev <= exit_pct:
                cur = 0
        pos[i] = cur
    return pos


# --------------------------------------------------------------------------
# 3) 布林带
# --------------------------------------------------------------------------

def positions_bollinger(closes: list[float], window: int, k: float) -> list[int]:
    """布林带：跌破下轨做多、突破上轨做空，回到中轨平仓。

    和 z-score 在数学上高度同源（下轨 = MA - k*SD 等价于 z <= -k），
    但仍然单独注册，因为两者的**退出规则不同**：z-score 在 ±exit_z 平仓，
    布林带要等价格穿过中轨。后者持仓更久、单笔期望更大，但回撤也更深，
    在趋势市里的暴露时间显著更长——这正好是我们要观察的差异。

    带子宽度随波动率自适应，所以它赚的钱里有一部分其实是「波动率均值回归」：
    波动率冲高时带子张开、不易触发；波动率坍缩时带子收窄、更容易在小区间
    里来回做。这部分收益在波动率聚集（GARCH 效应）明显的市场上尤其脆，
    因为带宽用的是历史波动率，永远慢半拍。

    失效条件：波动率聚集导致的带宽滞后、单边趋势把价格「贴」在一条带子上
    持续外扩（此时每一根都在触发同方向的反向仓位）。
    """
    n = len(closes)
    pos = [0] * n
    cur = 0
    for i in range(window - 1, n):
        mid, sd = _mean_sd(closes[i - window + 1: i + 1])
        if sd <= 0:
            cur = 0
            pos[i] = 0
            continue
        upper = mid + k * sd
        lower = mid - k * sd
        c = closes[i]
        if cur == 0:
            if c < lower:
                cur = 1
            elif c > upper:
                cur = -1
        elif cur > 0:
            if c >= mid:
                cur = 0
        else:
            if c <= mid:
                cur = 0
        pos[i] = cur
    return pos


# --------------------------------------------------------------------------
# 4) 带 regime gate 的版本
#
# 为什么门要单独做成函数而不是塞进上面三个里：基础策略的参数含义不能变，
# 否者「加了门」和「换了策略」就分不清了，ablation 也就失去意义。
# --------------------------------------------------------------------------

def positions_zscore_gated(closes: list[float], window: int, entry_z: float,
                           exit_z: float, ma: int = 100, slope_lb: int = 20,
                           slope_thr: float = 0.06) -> list[int]:
    """z-score + 震荡市门。

    门参数固定成 (100, 20, 6%)，不做网格——门的作用是剔除趋势段，
    它自己的参数如果也去优化，那这一族就等于在 5 个参数上做搜索，
    多重检验的分母会失控。100 日对应「季度级中枢」，20 日斜率是
    月级别的方向变化，6% 是这条均线一个月走 6% 就算明确的单边，
    这三个数字都是先验取整，不是从结果里反推的。
    """
    base = positions_zscore(closes, window, entry_z, exit_z)
    return _apply_gate(closes, base, ma, slope_lb, slope_thr)


def positions_ema_dev_gated(closes: list[float], span: int, entry_pct: float,
                            ma: int = 100, slope_lb: int = 20,
                            slope_thr: float = 0.06) -> list[int]:
    """EMA 偏离 + 震荡市门。门参数与上面一致，保证与 z-score 版可比。"""
    base = positions_ema_dev(closes, span, entry_pct)
    return _apply_gate(closes, base, ma, slope_lb, slope_thr)


def positions_bollinger_gated(closes: list[float], window: int, k: float,
                              ma: int = 100, slope_lb: int = 20,
                              slope_thr: float = 0.06) -> list[int]:
    """布林带 + 震荡市门。

    布林带本来带子就随波动率张开，理论上已经部分消化了「趋势=高波动」，
    但 2021 年那种低波动阴跌说明二者不等价：带宽窄、价格却一路下行，
    带子照样被反复触发。所以门仍然必要。
    """
    base = positions_bollinger(closes, window, k)
    return _apply_gate(closes, base, ma, slope_lb, slope_thr)


# --------------------------------------------------------------------------
# 预注册组合
# --------------------------------------------------------------------------

def _num(x: float) -> str:
    """参数进文件名/配置哈希，统一成紧凑写法（2.0 -> 2，1.5 -> 1.5）。"""
    return f"{x:g}"


def specs() -> list[FamilySpec]:
    """预注册的有限组合，共 22 组（上限 24，留 2 组余量）。

    一次性写死所有组合，是因为「跑完看到哪组差就换一组」正是 DSR 想惩罚
    的行为。参数网格选的都是研究者先验会用到的整数档，没有 1.7、23 这种
    从曲线形状上挑出来的数。

    配比逻辑：
      * z-score 3×2 = 6 —— 窗口覆盖两周/一月/两月，阈值覆盖「温和」与
        「极端」两档；
      * EMA 偏离 3×2 = 6 —— 与 z-score 同窗口、阈值换成百分比；
      * 布林带 2×2 = 4 —— 窗口只要两种，因为 k 与窗口高度共线；
      * gated 6 —— 每族取中间那组参数套门，避免「门最有利的参数 +
        基础最有利的参数」这种双重挑选。
    """
    out: list[FamilySpec] = []

    # --- 1. z-score：exit_z 固定 0.5，不参与网格 ---
    for w in (10, 20, 40):
        for ez in (1.5, 2.0):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"z{w}_e{_num(ez)}_x0.5",
                fn=positions_zscore,
                params={"window": w, "entry_z": ez, "exit_z": 0.5},
            ))

    # --- 2. EMA 偏离百分比 ---
    for span in (10, 20, 40):
        for ep in (0.02, 0.04):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"ema{span}_d{_num(ep * 100)}",
                fn=positions_ema_dev,
                params={"span": span, "entry_pct": ep},
            ))

    # --- 3. 布林带 ---
    for w in (20, 40):
        for k in (2.0, 2.5):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"bb{w}_k{_num(k)}",
                fn=positions_bollinger,
                params={"window": w, "k": k},
            ))

    # --- 4. regime gate：每族中间参数各 2 组 ---
    gate = {"ma": 100, "slope_lb": 20, "slope_thr": 0.06}
    for w in (20, 40):
        out.append(FamilySpec(
            family=FAMILY,
            name=f"g_z{w}_e2_x0.5",
            fn=positions_zscore_gated,
            params={"window": w, "entry_z": 2.0, "exit_z": 0.5, **gate},
        ))
    for span in (20, 40):
        out.append(FamilySpec(
            family=FAMILY,
            name=f"g_ema{span}_d4",
            fn=positions_ema_dev_gated,
            params={"span": span, "entry_pct": 0.04, **gate},
        ))
    for w in (20, 40):
        out.append(FamilySpec(
            family=FAMILY,
            name=f"g_bb{w}_k2",
            fn=positions_bollinger_gated,
            params={"window": w, "k": 2.0, **gate},
        ))

    return out
