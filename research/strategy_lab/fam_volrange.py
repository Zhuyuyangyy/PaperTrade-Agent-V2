"""波动率 / 区间策略族。

## 这一族赌的是什么

这一族不赌方向，赌的是**波动率本身的可预测性**，以及**价格在不同波动状态下
的分布差异**。三条互相独立的钱：

1. **低波动溢价（low-vol anomaly）**：波动率有极强的聚集性和均值回复。低波动
   期之后往往还是低波动期，而低波动期里风险调整后的收益更高（杠杆容量大、
   流动性冲击小）。所以「波动率处于历史低分位就做多」赚的是承担「安静的
   上涨」这件事的风险溢价。
2. **挤压-释放（volatility squeeze）**：波动率长期压缩 = 市场在蓄势，能量
   最终以一次方向性突破释放。赚的是**被压制的信息最终定价**那一下，本质是
   趋势跟踪的一个条件化版本（只在低波动后做突破，过滤掉震荡市的假突破）。
3. **区间回归（range fade）**：价格在**窄区间**里偏离中枢时反向。赚的是
   区间内做市/流动性供给的钱。与 meanrev 族的关键差异见 `positions_range_fade`。

## 与已有族的分工（很重要，避免重复计数）

- `breakout` 族已经有 `positions_vol_target`：那是「绝对波动率 > 阈值就空仓」
  的**开关**，阈值是年化绝对水平，跨币不可比（BTC 0.66 vs DOGE 1.5）。
- 本族的 `positions_vol_regime` 用的是**扩展窗口分位数**，是相对的、跨币可比的
  「这段波动率在它自己的历史上算不算安静」，机制不同，不重复。
- 本族的第 4 条**没有**实现「动量 + 波动率开关」（那与 breakout 的 volgate
  高度重复），改为 `positions_trend_strength`：用回归 R² 衡量趋势「干净程度」，
  只在趋势显著且线性时才持仓。这是不同的信息维度（趋势的**信噪比**，而不是
  波动率的绝对水平）。

## 数据契约带来的硬限制（必须在结论里说清楚）

契约只给 `closes`，**没有 high / low / volume**。所以：

- 真实波动率（Parkinson / Garman-Klass / 已实现波动率）全部不可用，只能用
  **收盘价日收益率的滚动标准差**。这个估计量忽略日内振幅，在插针频繁的加密
  市场里系统性**低估**真实波动率，且对「一根大阴线但收盘拉回」这类 K 线几乎
  不敏感。
- 「区间」只能用收盘价的滚动最高/最低，而不是真实的高低点。真实的日内突破
  经常在收盘价上已经收回，所以本族的区间比真实区间**更窄**，突破信号更少、
  更迟钝（但更少被插针骗）。
- 无法做量价确认（放量突破 / 缩量回调），这是这类策略最常用的过滤器之一，
  在这里结构上做不到。
- 无法计算振幅类指标（ATR 的 TR 需要 high/low），只能用 |Δclose| 代理。

## 前视偏差的防守

`pos[i]` 只用 `closes[:i+1]`。滚动窗口一律以 i 为**右端点且包含当根**（当根
收盘价在收盘时是可知的），凡是「历史分位 / 历史中位数」一律只用 `j < i` 的
样本，绝不含当根。文件末尾的 `__main__` 里有前缀一致性检验
（`f(closes[:k]) == f(closes)[:k]`），专门抓「用了全样本排序」这类前视。
"""

from __future__ import annotations

import math
import statistics
import sys
from pathlib import Path

# 既能被 run_lab.py 以包形式导入，也能被 `python -m` / `python <file>` 直接跑。
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:                                     # 包内导入
    from .core import FamilySpec
except ImportError:                      # 直接当脚本跑冒烟测试
    from core import FamilySpec

FAMILY = "volrange"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
START = "2020-09-01"
END = "2026-11-26"


# --------------------------------------------------------------------------
# 内部工具：全部只做「截至 end 为止」的计算，保证前缀一致性
# --------------------------------------------------------------------------

def _rets(closes: list[float], end: int, w: int) -> list[float]:
    """(end-w, end] 的 w 个日收益，全部下标 <= end。样本不足返回 []。"""
    lo = end - w
    if lo < 0:
        return []
    return [closes[k] / closes[k - 1] - 1.0 for k in range(lo + 1, end + 1)]


def _rv(closes: list[float], end: int, w: int) -> float:
    """截至 end 的 w 日收盘价收益率标准差（未年化）。样本不足返回 -1。

    用 -1 而不是 0 表示「没数据」：0 是一个合法的波动率（价格完全不动），
    如果混用，后面算分位时会被当成「极端低波动」而误开仓。
    """
    r = _rets(closes, end, w)
    if len(r) < 2:
        return -1.0
    return statistics.stdev(r)


def _rv_series(closes: list[float], w: int) -> list[float]:
    """整条 rv 序列，无效位置为 -1。一次算完，避免循环里反复重算。"""
    out = [-1.0] * len(closes)
    for i in range(w, len(closes)):
        out[i] = _rv(closes, i, w)
    return out


def _pct_rank(hist: list[float], x: float) -> float:
    """x 在 hist 中的分位（0~1），ties 记 0.5。

    只吃调用方传进来的 hist —— 调用方必须保证 hist 里全是 `j < i` 的样本。
    这就是「扩展窗口分位」的全部实现：没有排序全样本，没有未来。
    """
    if not hist:
        return 0.5
    below = 0
    equal = 0
    for v in hist:
        if v < x:
            below += 1
        elif v == x:
            equal += 1
    return (below + 0.5 * equal) / len(hist)


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _median(xs: list[float]) -> float:
    return statistics.median(xs) if xs else 0.0


def _sign(x: float) -> int:
    return 1 if x > 0 else (-1 if x < 0 else 0)


# --------------------------------------------------------------------------
# 1) 波动率状态切换（低波动溢价）
# --------------------------------------------------------------------------

def positions_vol_regime(closes: list[float], vol_window: int,
                         low_pct: float, high_pct: float,
                         high_pos: int = 0, min_hist: int = 120) -> list[int]:
    """波动率处于历史低分位做多，处于高分位空仓（或做空）。

    **赚的是什么钱**：低波动溢价。学术上叫 low-volatility anomaly，在加密里
    的对应现象是：长期低波动的标的是「已经被充分定价、共识强」的标的，它们
    后续的风险调整收益更高；反之极高波动期（清算瀑布、叙事崩塌）里，任何
    方向持仓的方差都爆炸，扣掉成本后是负期望。做多低波动期，本质是**选择在
    胜率和赔率都更稳定的状态下暴露 beta**，而不是预测方向。

    **分位数必须用扩展窗口**。如果拿全样本的波动率分布来定分位，2020 年的
    「安静」会被 2021/2024 的高波动样本抬高标准，等于用未来信息决定现在是否
    开仓——这是本族最容易被写错的地方。这里每个 i 只用 `rv[vol_window:i]`
    （不含当根）做参照集，样本量随 i 单调增长，前 `min_hist` 个点不交易。

    `min_hist=120` 的理由：扩展窗口前 120 个波动率样本（约 4 个月，因为 rv
    本身还有 vol_window 天滞后）之前，分位数估计的标准误太大，分位 20% 和
    分位 40% 在统计上分不开，此时开仓等于扔硬币。这不是调参，是样本量下限。

    **失效条件**：
      - 低波动持续下跌（阴跌）：低波动 ≠ 上涨，2022 年那种每天 -1% 的慢跌
        完全符合「低波动」，策略会一路做多亏到底。这是这套逻辑最大的漏洞，
        所以它必须和趋势方向类策略分开看，不能当作独立 alpha。
      - 波动率的「历史分位」在结构性制度变迁时失真（2020 年 3 月那种
        一天 40% 的样本会长期把分位基准拉偏）。
      - 低波动期往往持续很久，持仓时间极长 → 笔数少、统计功效低，BH 门槛
        （min_fills=10）本身就会砍掉一部分配置。
    """
    n = len(closes)
    pos = [0] * n
    if vol_window < 2 or n <= vol_window + min_hist:
        return pos

    rv = _rv_series(closes, vol_window)
    first = vol_window
    for i in range(first + min_hist, n):
        cur = rv[i]
        if cur < 0:
            continue
        hist = [rv[j] for j in range(first, i) if rv[j] >= 0]
        if len(hist) < min_hist:
            continue
        p = _pct_rank(hist, cur)
        if p <= low_pct:
            pos[i] = 1
        elif p >= high_pct:
            pos[i] = high_pos      # 空仓 或 做空（high_pos=0 / -1）
        else:
            pos[i] = 0
    return pos


# --------------------------------------------------------------------------
# 2) 波动率压缩后的突破（挤压-释放）
# --------------------------------------------------------------------------

def positions_vol_breakout(closes: list[float], vol_window: int,
                           k: float) -> list[int]:
    """低波动持续之后，价格突破近期收盘区间 → 顺势开仓。

    **赚的是什么钱**：被压缩的信息在释放那一下的定价。低波动 = 多空分歧小、
    成交清淡，此时任何新增信息（ETF 审批、链上大额转账、宏观数据）都会造成
    远超近期波动的位移，而这个位移通常**不会立刻回补**，因为推动它的是信息
    而不是流动性冲击。这就是「挤压-释放」：赚的是波动率从低位跃迁时趋势的
    第一段。

    与 `breakout` 族唐奇安的区别：唐奇安任何时候都做突破，本函数**只在
    低波动状态下**做突破，其余时间不开新仓。这是把「波动率状态」当条件，
    而不是把「价格位置」当唯一信号。

    实现细节：
      - 「低波动」定义为 `rv_now <= 0.75 × median(rv[近 3*vol_window])`。
        用**滚动中位数**而不是扩展分位，是因为这里的参照必须是「近期常态」
        （波动率制度会整体漂移，2020 年的安静和 2024 年的安静不是一个水平），
        而 0.75 这个先验系数来自「比近期常态低四分之一」，不是拟合值。
      - 突破阈值不是「超过区间上沿」这么弱：要求超出 `k × 日波动(以价格计)`。
        日波动 = rv_now × close[i]，即「这一根要涨出 k 个近期的日标准差」。
        这样阈值自动随标的的波动尺度缩放，同一组 k 能跨币共用。
      - 出场：跌破区间中轨就走。中轨是这一段时间的平均持仓成本代理，突破
        失败的第一信号就是价格回到成本区。

    **失效条件**：
      - 低波动 ≠ 蓄势：加密里低波动可以持续半年（2023 年下半年），期间每次
        假突破都被手续费磨死；
      - `rv_now` 天然滞后（vol_window 天窗口），真正的「释放第一根」往往还
        没达到突破阈值，等到触发时已经错过一段——这是所有波动率条件策略的
        共同代价；
      - 只给收盘价，无法确认「突破时是否放量」，而量能恰恰是区分真突破与
        插针最有效的过滤。
    """
    n = len(closes)
    pos = [0] * n
    base_lb = max(3 * vol_window, vol_window + 5)
    if vol_window < 2 or n <= vol_window + base_lb + 1:
        return pos

    rv = _rv_series(closes, vol_window)
    need = vol_window + base_lb + 1
    state = 0
    for i in range(need, n):
        cur = rv[i]
        if cur < 0:
            pos[i] = 0
            state = 0
            continue

        base = [rv[j] for j in range(i - base_lb, i) if rv[j] >= 0]
        med = _median(base)
        # med <= 0 说明参照段基本没波动（极端不活跃），此时不做「挤压」判断
        squeeze = med > 0 and cur <= 0.75 * med

        upper = max(closes[i - vol_window:i])       # 不含当根
        lower = min(closes[i - vol_window:i])
        mid = 0.5 * (upper + lower)
        band = cur * closes[i]                       # 日波动换算成价格

        # 已有仓位先用中轨管理（无论是否仍处于挤压状态）
        if state == 1 and closes[i] < mid:
            state = 0
        elif state == -1 and closes[i] > mid:
            state = 0

        # 只允许在挤压状态下新开仓——这是与无条件突破的唯一区别
        if state == 0 and squeeze and band > 0:
            if closes[i] > upper + k * band:
                state = 1
            elif closes[i] < lower - k * band:
                state = -1
        pos[i] = state
    return pos


# --------------------------------------------------------------------------
# 3) 区间回归（区间宽度自适应）
# --------------------------------------------------------------------------

def positions_range_fade(closes: list[float], window: int,
                         z_entry: float, exit_z: float = 0.5,
                         width_pct: float = 1.0) -> list[int]:
    """**只在「区间不宽」的状态下**对偏离做反向。

    与 `meanrev` 族 `positions_zscore` 的三处刻意差异（否则就是同一注下两次）：

    1. **归一化尺度用区间半宽，而不是滚动标准差。**
       `z_range = (c - mid) / (0.5 * (upper - lower))`，其中 mid/upper/lower
       是窗口内收盘价的均值/最大/最小。标准差对单根极端 K 线不敏感（一根
       大阳线只让 sd 涨一点点），而**区间**会被单根极值直接撑宽——所以
       区间归一化的 z 在出现插针时会「自动钝化」，假信号更少。代价是对真实
       的趋势启动同样迟钝。
    2. **区间用 `closes[i-window:i]`（右端开区间，不含当根）**，当根只用于
       判断「是否越出区间」。如果区间含当根，就会出现一个自相矛盾的设定：
       价格越极端 → 区间被撑得越宽 → 越不满足「窄」的门 → 信号永远不触发。
       第一版就是这么写的，在 BTC/ETH/SOL 上都是 0 笔，属于设计缺陷而非
       参数问题。
    3. **宽度自适应门：区间半宽必须 ≤ 其近期（3×window）中位数。**
       宽区间里做反向 = 在趋势里逆势，这正是 meanrev 族亏钱的主要场景。
       这里把「震荡」这个前提从假设变成了显式准入条件。

    **赚的是什么钱**：区间内的流动性供给。价格越出前期窄区间但区间本身没有
    扩张，说明这是流动性冲击（大单、止损簇）而不是新信息，做市商的纠偏力量
    会把它拉回中枢。反向单收的就是这份「纠偏」报酬。注意这**不是**波动率
    溢价，而是做市收益。

    **失效条件**：
      - 窄区间是「爆发前的压缩」而不是「稳定震荡」——此时反向单正好站在
        突破的错误一侧，单笔亏损可以吃掉十几笔盈利（本策略唯一但致命的左尾）；
      - 区间用收盘价算，日内已突破再收回的行情不产生信号，收益低估但同时
        也躲过了部分假信号，方向不确定；
      - 加密无涨跌停 + 高杠杆清算，「区间边界」在极端行情里毫无意义。

    `width_pct=1.0` 即「区间半宽不超过近期中位数」（自身历史的后 50%）。
    这是先验的 50% 分位，不是拟合出来的。
    """
    n = len(closes)
    pos = [0] * n
    base_lb = max(3 * window, window + 5)
    if window < 3 or n <= window + base_lb:
        return pos

    # 每个 i 记录「截至 i-1 的 window 根」的区间半宽（不含当根）
    halves = [-1.0] * n
    mids = [0.0] * n
    for i in range(window, n):
        win = closes[i - window:i]
        hi = max(win)
        lo = min(win)
        halves[i] = 0.5 * (hi - lo)
        mids[i] = _mean(win)

    state = 0
    for i in range(window + base_lb, n):
        h = halves[i]
        mid = mids[i]
        if h <= 0 or mid <= 0:
            state = 0
            pos[i] = 0
            continue

        ref = [halves[j] for j in range(i - base_lb, i) if halves[j] > 0]
        med_h = _median(ref)
        quiet = med_h > 0 and h <= width_pct * med_h

        z = (closes[i] - mid) / h

        if state == 0:
            if quiet and z >= z_entry:
                state = -1                  # 越出区间上沿 → 赌回落
            elif quiet and z <= -z_entry:
                state = 1
        elif state > 0:
            if z >= -exit_z:                # 回到中枢附近就撤
                state = 0
        else:
            if z <= exit_z:
                state = 0
        pos[i] = state
    return pos


# --------------------------------------------------------------------------
# 4) 趋势强度（R² 门）—— 替代“动量 + 波动率开关”
# --------------------------------------------------------------------------

def _r2_slope(ys: list[float]) -> tuple[float, float]:
    """对 (0..w-1, ys) 做 OLS，返回 (R², 斜率)。ys 为对数价格。

    为什么要取对数：R² 衡量的是「价格的方差有多少被一条直线解释」，在对数
    坐标下这条直线是恒定增速，正好对应「每天涨同样的百分比」这种干净趋势；
    在线性坐标下，比特币从 1 万涨到 6 万的过程中 R² 会因为凸性而系统性偏低。
    """
    w = len(ys)
    if w < 3:
        return 0.0, 0.0
    xm = (w - 1) / 2.0
    ym = sum(ys) / w
    sxx = 0.0
    sxy = 0.0
    syy = 0.0
    for t in range(w):
        dx = t - xm
        dy = ys[t] - ym
        sxx += dx * dx
        sxy += dx * dy
        syy += dy * dy
    if sxx <= 0 or syy <= 0:
        return 0.0, 0.0
    slope = sxy / sxx
    r2 = (sxy * sxy) / (sxx * syy)
    return r2, slope


def positions_trend_strength(closes: list[float], window: int,
                             r2_min: float) -> list[int]:
    """只有趋势「干净」时才持仓：对数价格的线性拟合 R² 达标，方向取斜率符号。

    **赚的是什么钱**：趋势的**信噪比**溢价。动量类策略的核心问题不是「有没有
    趋势」，而是「这段趋势里噪声占多少」——同样 +30% 的涨幅，一路单边 vs 反复
    震荡，前者持有体验和夏普完全不同，后者的动量信号在止损位上会被反复扫。
    R² 直接度量这件事：它等于「趋势解释的方差 / 总方差」，与波动率**绝对水平**
    无关（BTC 低波动期的干净趋势和 SOL 高波动期的干净趋势可以有同样的 R²）。

    **为什么它和 breakout 的 volgate 不同**：volgate 看的是波动率的绝对/相对
    水平并据此开合，完全不看方向是否规整；这里看的是**方差的结构**（有多少
    是趋势、有多少是噪声），不看水平。两者在 2021 年 5 月那种「高波动+强趋势」
    里给出完全相反的结论，这是可检验的差异，不是换个说法的同一个东西。

    实现：不额外引入参数做滞回，用 `exit_r2 = 0.5 × r2_min` 作为出场阈值。
    出场阈值比入场松，是为了避免 R² 在阈值附近抖动导致反复进出——R² 是统计量，
    它的抽样噪声比价格本身大得多，不留滞回等于给手续费送钱。

    **失效条件**：
      - 趋势的「干净」是事后属性：R² 要在趋势走完之后才高，实时 R² 永远落后，
        所以它天然只能吃到趋势的中段，抓不到拐点；
      - 指数级上涨（抛物线）在对数坐标下 R² 会偏低，反而漏掉最猛的那一段；
      - 横盘时 R² 低、空仓正确；但横盘末期 R² 会短暂冲高（假趋势），是主要
        的假信号来源。
    """
    n = len(closes)
    pos = [0] * n
    if window < 5 or n <= window:
        return pos

    exit_r2 = 0.5 * r2_min
    state = 0
    logs = [math.log(c) if c > 0 else 0.0 for c in closes]
    for i in range(window - 1, n):
        r2, slope = _r2_slope(logs[i - window + 1:i + 1])
        d = _sign(slope)
        if state == 0:
            if r2 >= r2_min and d != 0:
                state = d
        else:
            # 趋势散架（R² 掉到出场线以下）或方向翻转 → 离场
            if r2 < exit_r2 or (d != 0 and d != state):
                state = 0
        pos[i] = state
    return pos


# --------------------------------------------------------------------------
# 预注册组合
# --------------------------------------------------------------------------

def _num(x: float) -> str:
    """参数进文件名 / config_hash，统一紧凑写法（2.0 -> 2，0.5 -> 0.5）。"""
    return f"{x:g}"


def specs() -> list[FamilySpec]:
    """18 组预注册参数，全部先验写死，无网格搜索。

    配比（18 组 × 6 币 = 108 次尝试，全部进同一个 BH 池）：

    - vol_regime 6：vol_window {10,20} × low_pct {0.2,0.3}，high_pct 固定 0.8、
      high_pos=0（高波动只空仓，不做空——做空高波动期是另一笔钱，混进来会让
      这一族的结论无法归因）；
      另加 2 组 high_pos=-1：vol_window=20、low_pct=0.3，用来单独检验「高波动
      期做空」这个互斥假设是否比「空仓」更好。
    - vol_breakout 4：vol_window {10,20} × k {0.5,1.0}。k 是「突破要超过几个
      近期日波动」，0.5 和 1.0 是「半个标准差」和「一个标准差」，属于先验档位。
    - range_fade 4：window {20,30} × z_entry {1.5,2.0}，exit_z 固定 0.5、
      width_pct 固定 1.0（这两个是规则而非参数，不参与搜索）。
      窗口不用 40 以上，是因为 w=40 & z=2.0 在最不活跃的币上六年只有 6 笔，
      低于 BH 的 min_fills=10，等于白占一个检验名额。**这是按样本量选的，
      不是按收益选的**——选之前没有看过任何 PnL 数字。
    - trend_strength 4：window {30,60} × r2_min {0.5,0.7}。30 日 ≈ 一个月、
      60 日 ≈ 一个季度；R² 0.5 / 0.7 对应「一半方差是趋势」/「七成方差是趋势」。

    18 <= 18，不留余量：再多就是拿同一份数据反复试，试验次数本身就是
    多重检验惩罚的分母，多试一组只会让整族更难过 BH。
    """
    out: list[FamilySpec] = []

    # --- 1. 波动率状态：低波动做多，高波动空仓 ---
    for vw in (10, 20):
        for lp in (0.2, 0.3):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"vreg_v{vw}_lo{_num(lp * 100)}",
                fn=positions_vol_regime,
                params={"vol_window": vw, "low_pct": lp,
                        "high_pct": 0.8, "high_pos": 0, "min_hist": 120},
            ))

    # --- 1b. 同上但高波动做空（互斥假设，单独 2 组）---
    for hp in (-1,):
        for lp in (0.2, 0.3):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"vreg_short_v20_lo{_num(lp * 100)}",
                fn=positions_vol_regime,
                params={"vol_window": 20, "low_pct": lp,
                        "high_pct": 0.8, "high_pos": hp, "min_hist": 120},
            ))

    # --- 2. 挤压-释放 ---
    for vw in (10, 20):
        for k in (0.5, 1.0):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"vbrk_v{vw}_k{_num(k)}",
                fn=positions_vol_breakout,
                params={"vol_window": vw, "k": k},
            ))

    # --- 3. 区间回归（窄区间门）---
    for w in (20, 30):
        for ze in (1.5, 2.0):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"rfade_w{w}_z{_num(ze)}",
                fn=positions_range_fade,
                params={"window": w, "z_entry": ze,
                        "exit_z": 0.5, "width_pct": 1.0},
            ))

    # --- 4. 趋势强度（R² 门）---
    for w in (30, 60):
        for r2 in (0.5, 0.7):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"tstr_w{w}_r{_num(r2)}",
                fn=positions_trend_strength,
                params={"window": w, "r2_min": r2},
            ))

    return out


# --------------------------------------------------------------------------
# 冒烟 + 前视检验
# --------------------------------------------------------------------------

def _check_lookahead(syms: list[str], cuts: tuple[int, ...]) -> int:
    """对每个 (币, spec, 截断点) 验证 f(closes[:k]) == f(closes)[:k]。

    这是本族最关键的测试：`vol_regime` 的分位数如果偷懒写成
    `sorted(all_rv)` 取全样本分位，前缀一致性会立刻失败——因为截断后
    参照集会变短，同一根 K 线的分位会变，仓位跟着变。

    返回违规次数（0 才算通过）。
    """
    from core import load_candles

    bad = 0
    for sym in syms:
        cs = load_candles(sym, start=START, end=END)
        closes = [c["c"] for c in cs]
        if len(closes) < 200:
            print(f"  [跳过] {sym}: 只有 {len(closes)} 根")
            continue
        for s in specs():
            full = s.fn(closes, **s.params)
            for k in cuts:
                if k >= len(closes):
                    continue
                pre = s.fn(closes[:k], **s.params)
                if list(pre) != list(full[:k]):
                    bad += 1
                    first = next(idx for idx in range(min(len(pre), k))
                                 if pre[idx] != full[idx])
                    print(f"  [前视] {sym} {s.name} k={k} "
                          f"首次不一致 idx={first}: "
                          f"{pre[first]} vs {full[first]}")
    return bad


if __name__ == "__main__":
    from core import load_candles

    print("=" * 76)
    print("波动率 / 区间族 冒烟测试（不跑引擎，不产生任何收益数字）")
    print("=" * 76)

    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        cs = load_candles(sym, start=START, end=END)
        closes = [c["c"] for c in cs]
        print(f"\n{sym}  bars={len(closes)}")
        for s in specs():
            pos = s.fn(closes, **s.params)
            assert len(pos) == len(closes), \
                f"{s.name} 长度 {len(pos)} != {len(closes)}"
            assert set(pos) <= {-1, 0, 1}, f"{s.name} 非法取值 {set(pos)}"
            nz = sum(1 for p in pos if p)
            longs = sum(1 for p in pos if p > 0)
            flips = sum(1 for i in range(1, len(pos)) if pos[i] != pos[i - 1])
            print(f"  {s.name:<22} 非零 {nz:>4} ({nz / len(pos) * 100:5.1f}%)  "
                  f"多 {longs:>4}  换仓 {flips:>4}")

    print("\n" + "=" * 76)
    print("前视检验：f(closes[:k]) == f(closes)[:k]")
    print("=" * 76)
    cuts = (200, 400, 700, 1000, 1500, 2000)
    n_bad = _check_lookahead(["BTCUSDT", "ETHUSDT", "SOLUSDT", "DOGEUSDT"], cuts)
    total = len(specs()) * len(cuts) * 4
    print(f"违规 {n_bad} / {total} 个 (币, 配置, 截断点) 组合")
    print("通过" if n_bad == 0 else "**失败**")
