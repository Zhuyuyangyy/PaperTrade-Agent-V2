"""突破 / 波动率策略族。

## 这一族在赌什么

价格突破前 N 根的最高价时做多、跌破最低价时做空。这是最古老的趋势跟踪
形态（海龟、唐奇安通道），背后的钱来自**序列相关**：趋势一旦启动，短期内
延续的概率高于随机。注意它和 TSMOM 不是同一笔钱——TSMOM 看「过去 N 天涨
了没有」，突破看「是否创了 N 天新高」，一个看累计幅度、一个看极值位置，
在震荡市里两者会给相反信号。

**这一族最大的敌人是「假突破」。** 加密市场里没有涨跌停、没有熔断，插针
-15% 再拉回是常态（杠杆清算瀑布），所以「通道突破」在日线上有相当比例的
样本是流动性扫单而不是趋势起点。这就是为什么本文件同时实现：

- `positions_donchian` / `positions_breakout_atr` —— 突破有效的假设；
- `positions_channel_reversion` —— 突破失败反转的假设。

**两个互斥的假设必须同时测。** 只测其中一个，等于先选边站再找证据：如果
突破族全亏，你没法区分「突破无效」和「突破有效但被假突破吃掉」；如果反转
族也全亏，那才说明通道边缘这个位置本身没有信息。

## 数据契约带来的妥协（必须在报告里说清楚）

契约只给 `closes`，没有 high/low。所以：

- 唐奇安通道用**收盘价**的滚动最高/最低，比真实的海龟（用 high/low）更迟钝，
  突破会被推迟到收盘确认，信号更少但更少被插针骗；
- ATR 只能用**收盘价绝对日变动**的均值近似 True Range。真实的 TR 含跳空与
  日内振幅，这个代理会系统性低估波动，于是「突破幅度 > k×ATR」的门槛实际上
  比标称更松。这一点在解释 atr_mult 结果时必须记住。

## 前视偏差的防守

所有通道都写成 `closes[i-n:i]`（右端开区间），**绝不含当根**。`closes[i]`
只用来判断「是否突破」，不参与通道计算。`positions[i]` 的全部输入下标 <= i。
"""

from __future__ import annotations

import math
import statistics

try:                                     # run_lab 以包方式导入
    from .core import FamilySpec
except ImportError:                      # 直接当脚本跑冒烟测试
    from core import FamilySpec


FAMILY = "breakout"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
START = "2020-09-01"
END = "2026-11-26"

# 年化用的天数。日线、24/7 交易，用 365 而不是 252——用 252 会把年化波动
# 压低 20%，相当于偷偷放宽了后面的波动率开关。
ANN_DAYS = 365


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------

def _daily_rets(closes: list[float], end: int, w: int) -> list[float]:
    """取 (end-w, end] 区间的日收益，全部下标 <= end。"""
    lo = end - w
    return [closes[k] / closes[k - 1] - 1.0 for k in range(lo + 1, end + 1)]


def _ann_vol(closes: list[float], end: int, w: int) -> float:
    """截至 end 的 w 日实现波动率（年化）。样本不足返回 0。"""
    if end - w < 1:
        return 0.0
    r = _daily_rets(closes, end, w)
    if len(r) < 2:
        return 0.0
    return statistics.stdev(r) * math.sqrt(ANN_DAYS)


def _atr_proxy(closes: list[float], end: int, w: int) -> float:
    """用收盘价绝对变动近似 ATR（契约无 high/low，见模块注释）。"""
    if end - w < 1:
        return 0.0
    trs = [abs(closes[k] - closes[k - 1]) for k in range(end - w + 1, end + 1)]
    return statistics.fmean(trs)


# --------------------------------------------------------------------------
# 1. 唐奇安通道
# --------------------------------------------------------------------------

def positions_donchian(closes: list[float], entry_n: int, exit_n: int) -> list[int]:
    """唐奇安通道突破：创 entry_n 日新高做多，创 entry_n 日新低做空。

    赚钱逻辑：趋势延续。价格能创 N 日新高，说明这一段时间的买方在持续
    吃掉所有卖盘，信息（新增资金、叙事、ETF 流入）通常是分批进入的，而不
    是一次性定价完毕——这就是动量溢价的来源。

    出场用较短（或较长）的 exit_n 通道：多头跌破 exit_n 日最低价就走。
    出场通道比入场通道窄 = 移动止盈，把利润锁在趋势末端；宽 = 给趋势更多
    呼吸空间但回吐更多。

    **退化情形（必须知道）**：exit_n >= entry_n 时，出场通道就是入场通道，
    多头一跌破就是空头入场点，于是策略变成「永不空仓、只反手」。这不是 bug，
    是经典海龟系统的原样行为，但它意味着这类配置在横盘里会被反复打脸，
    交易次数也最多。

    失效条件：
      - 低波动横盘：上下轨频繁被穿又快速收回，每次都是「突破-止损-反向突破」；
      - 单边急跌后的 V 形反转：突破入场正好买在反抽前的最后一跌上；
      - 参数对波动率水平敏感，2021 和 2024 的「一个 ATR」不是同一个尺度的钱。
    """
    n = len(closes)
    pos = [0] * n
    need = max(entry_n, exit_n)
    if n <= need or entry_n < 2 or exit_n < 2:
        return pos

    state = 0                                    # 0 空仓 / 1 多 / -1 空
    for i in range(need, n):
        c = closes[i]
        upper = max(closes[i - entry_n:i])       # 不含当根
        lower = min(closes[i - entry_n:i])
        x_up = max(closes[i - exit_n:i])
        x_dn = min(closes[i - exit_n:i])

        if state == 0:
            if c > upper:
                state = 1
            elif c < lower:
                state = -1
        elif state == 1:
            if c < x_dn:
                # 出场同时若已跌破入场下轨，直接反手做空（海龟的连续系统）
                state = -1 if c < lower else 0
        else:
            if c > x_up:
                state = 1 if c > upper else 0
        pos[i] = state
    return pos


# --------------------------------------------------------------------------
# 2. 突破 + ATR 过滤
# --------------------------------------------------------------------------

def positions_breakout_atr(closes: list[float], entry_n: int,
                           atr_window: int, atr_mult: float) -> list[int]:
    """只有突破幅度超过 atr_mult × ATR 才认账，过滤假突破。

    赚钱逻辑与唐奇安相同（趋势延续），区别在于**入场质量**：普通的「收盘
    高于前 N 日最高价 0.1%」在噪声里俯拾皆是，扣掉 4bp 手续费 + 滑点后大概
    率是负期望。要求突破超出通道至少 k 个 ATR，等价于要求这一根 K 线的
    推动力显著大于近期平均波动——用一个自由度换更少的假信号。

    k 的经济含义：k 越大越像「等回调确认」，入场越晚、越少假突破、也越容易
    错过 V 形反转的第一段。k=0 时退化为唐奇安（但出场不同，见下）。

    出场：回到通道中轨就平。中轨是「这 N 天的平均持仓成本」的粗略代理，
    跌破它说明突破的推动者已经失败。

    失效条件：
      - 波动率聚集（GARCH 效应）：ATR 是滞后的，剧烈行情里当根的实际波动远
        大于过去 atr_window 日均值，k×ATR 的门槛形同虚设；
      - 收盘价代理低估 TR，门槛系统性偏松（见模块注释）；
      - 中轨出场在强趋势里会太早离场，趋势越长越吃亏。
    """
    n = len(closes)
    pos = [0] * n
    need = max(entry_n, atr_window) + 1
    if n <= need or entry_n < 2 or atr_window < 2:
        return pos

    state = 0
    for i in range(need, n):
        c = closes[i]
        upper = max(closes[i - entry_n:i])
        lower = min(closes[i - entry_n:i])
        mid = 0.5 * (upper + lower)
        atr = _atr_proxy(closes, i, atr_window)
        thr = atr_mult * atr

        if state == 0:
            if c - upper > thr:
                state = 1
            elif lower - c > thr:
                state = -1
        elif state == 1:
            if c < mid:
                state = -1 if (lower - c > thr) else 0
        else:
            if c > mid:
                state = 1 if (c - upper > thr) else 0
        pos[i] = state
    return pos


# --------------------------------------------------------------------------
# 3. 波动率开关（不是方向策略）
# --------------------------------------------------------------------------

def positions_vol_target(closes: list[float], lookback: int,
                         target_vol: float, mom_n: int = 20) -> list[int]:
    """动量方向 + 波动率开关：实现波动率高于 target_vol 就空仓。

    **这不是一个独立的方向策略，是仓位调节层。** 教科书里的波动率目标是把
    仓位乘以 target_vol/realized_vol，但这个引擎每笔等权、仓位只能是 -1/0/1，
    连续缩放表达不出来。能在整数契约里表达的唯一形式是**二元开关**：
    波动率超过阈值 → 完全空仓；否则按动量方向满仓。

    为什么这个开关可能赚钱：
      - 波动率有强聚集性和均值回复，高波动期往往伴随趋势反转与流动性枯竭，
        此时动量的信噪比最差、滑点最大；
      - 高波动期单笔亏损的绝对值大，等权引擎下会主导整体方差。

    代价：波动率在高位停留的时间往往正是大趋势的主升段（2021 年 5 月、
    2024 年初），开关会把这些最赚钱的段落切掉。所以这是个**方差换收益**
    的交易，net_mean 可能下降、但回撤和 CI 宽度应该改善——只报均值不看
    方差会误判它。

    target_vol 用年化口径：BTC 日线长期约 0.66，ETH 0.86，SOL/DOGE 1.1~1.9。
    取 0.8 大约切掉 20%~45% 的 bar，取 1.2 只切尾部。

    失效条件：
      - 波动率与未来收益在样本内负相关、样本外不成立（这类条件化规则最容易
        在 2020-2021 的特定路径上拟合出来）；
      - 阈值是绝对水平而非分位数，跨币、跨年代不可比——是同一个参数在 6 个
        币上共用，本质是一次 6 倍的同一注。
    """
    n = len(closes)
    pos = [0] * n
    need = max(lookback, mom_n) + 1
    if n <= need or lookback < 2:
        return pos

    for i in range(need, n):
        if _ann_vol(closes, i, lookback) > target_vol:
            pos[i] = 0
            continue
        ref = closes[i - mom_n]
        if closes[i] > ref:
            pos[i] = 1
        elif closes[i] < ref:
            pos[i] = -1
        else:
            pos[i] = 0
    return pos


# --------------------------------------------------------------------------
# 4. 通道反转（假突破）
# --------------------------------------------------------------------------

def positions_channel_reversion(closes: list[float], window: int,
                                touch_pct: float) -> list[int]:
    """价格触及通道边缘就反向：赌假突破。

    **与 1/2 的经济机制完全相反**——如果 1/2 亏钱而这里赚钱，说明这个市场
    的日线极值是流动性陷阱而不是趋势起点；两者同时亏钱，说明「通道位置」
    本身没有可交易的信息，任何方向的规则都只是换了个方式付手续费。

    赚钱逻辑：做市商/清算引擎制造的插针。价格快速打到 N 日极值会触发止损
    单与强制平仓，这些是被动单而非信息驱动的成交，因此会均值回复。买入
    这种「被迫卖出」的流动性冲击，赚的是流动性溢价。

    实现规则：
      - touch_pct = 0：收盘价站在前 window 根的最高价之上即做空（反之做多）；
      - touch_pct > 0：距离边缘还差 touch_pct 就算触及（更早进场、更多信号）。
    出场：回到通道中轨（止盈）。
    止损：反向越过边缘一个**通道宽度**（固定 1.0 倍，不引入第六个自由参数）。
    没有这个止损，反转策略的亏损分布是无下界的，在趋势市里会吃掉所有利润，
    而引擎只报每笔均值、看不出左尾。

    失效条件：
      - 单边趋势市：边缘被反复突破，止盈永远不到、止损次次触发，是最坏的
        情形（2020Q4、2021Q1 的 BTC）；
      - 加密日线极值的「插针」在收盘价上往往已经修复，收盘价确认会吃掉
        大部分反转收益（这是数据契约的代价，不是策略的错，但要知道）。
    """
    n = len(closes)
    pos = [0] * n
    if n <= window or window < 2:
        return pos

    state = 0
    for i in range(window, n):
        c = closes[i]
        upper = max(closes[i - window:i])
        lower = min(closes[i - window:i])
        mid = 0.5 * (upper + lower)
        width = upper - lower
        up_touch = upper * (1.0 - touch_pct)
        dn_touch = lower * (1.0 + touch_pct)

        if state == 0:
            if c >= up_touch:
                state = -1                        # 触上轨 → 做空
            elif c <= dn_touch:
                state = 1                         # 触下轨 → 做多
        elif state == -1:
            # 止盈回中轨；或突破得到确认（越过上轨一个通道宽）则止损离场
            if c <= mid or (width > 0 and c > upper + width):
                state = 0
        else:
            if c >= mid or (width > 0 and c < lower - width):
                state = 0
        pos[i] = state
    return pos


# --------------------------------------------------------------------------
# 预注册组合
# --------------------------------------------------------------------------

def specs() -> list[FamilySpec]:
    """16 组预注册参数，全部无拟合、事先写死。

    刻意**不做**参数网格搜索再挑最好的报告——那正是 trial ledger 要防的事。
    这里给出的是「先验上说得通的格子」，让 BH 一次把整族的多重检验算进去。

    组合（16 组 × 6 币 = 96 次尝试，全部进同一个 BH 池）：

    - donchian            6：entry {55,20} × exit {20,10,5}
                          经典海龟 55/20 是主假设；exit=5 是「退出速度敏感性」
                          探针，若 55/5 与 55/20 结论相反，说明结果由出场参数
                          决定，整个族不可信。
    - breakout_atr        4：entry {20,55} × atr_mult {0.5,1.0}，atr_window=14
    - vol_target gate     2：lookback=20，target_vol {0.8,1.2}
                          （原计划「用唐奇安最优参数做底」，但那需要在同一段
                          数据上先挑参数再评估，属于选择性偏差；改用事先写死
                          的 20 日动量做方向层，是同一经济含义的更干净版本）
    - channel_reversion   4：window {20,55} × touch_pct {0.0,0.02}

    预注册总数 16 <= 20，留 4 格余量不动——留给下一轮基于本轮**失败**的
    定向修补，而不是现在顺手多试几个。
    """
    out: list[FamilySpec] = []

    # 唐奇安：classic + 退出速度探针
    for e in (55, 20):
        for x in (20, 10, 5):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"donchian_e{e}_x{x}",
                fn=positions_donchian,
                params={"entry_n": e, "exit_n": x},
            ))

    # 突破 + ATR 过滤
    for e in (20, 55):
        for k in (0.5, 1.0):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"batr_e{e}_k{k}",
                fn=positions_breakout_atr,
                params={"entry_n": e, "atr_window": 14, "atr_mult": k},
            ))

    # 波动率开关
    for tv in (0.8, 1.2):
        out.append(FamilySpec(
            family=FAMILY,
            name=f"volgate_n20_v{tv}",
            fn=positions_vol_target,
            params={"lookback": 20, "target_vol": tv},
        ))

    # 通道反转（假突破）
    for w in (20, 55):
        for t in (0.0, 0.02):
            out.append(FamilySpec(
                family=FAMILY,
                name=f"chrev_w{w}_t{t}",
                fn=positions_channel_reversion,
                params={"window": w, "touch_pct": t},
            ))

    return out


if __name__ == "__main__":
    # 冒烟测试：只验证形状/非零/不抛异常，不跑引擎，不产生任何结果数字。
    from core import load_candles

    cs = load_candles("BTCUSDT", start=START, end=END)
    closes = [c["c"] for c in cs]
    print(f"BTCUSDT bars={len(closes)}")
    for s in specs():
        pos = s.fn(closes, **s.params)
        assert len(pos) == len(closes), f"{s.name} 长度 {len(pos)} != {len(closes)}"
        assert set(pos) <= {-1, 0, 1}, f"{s.name} 非法取值 {set(pos)}"
        nz = sum(1 for p in pos if p)
        flips = sum(1 for i in range(1, len(pos)) if pos[i] != pos[i - 1])
        print(f"  {s.name:<22} 非零 {nz:>4} ({nz / len(pos) * 100:5.1f}%)  "
              f"换仓 {flips:>4}")
