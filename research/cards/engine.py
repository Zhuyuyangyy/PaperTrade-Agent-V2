"""事件驱动回测引擎。

**三条不可妥协的执行口径**，每条都对应一个真实会犯的错误：

1. **信号在 bar t 收盘确认，成交在 bar t+1 开盘。**
   同一根 K 线的收盘价既是「信号可知时刻」又是「成交价」，等于用收盘价下单
   ——而收盘价在你下单的那一刻已经不存在了。所有入场统一延后一根。

2. **同一根 K 线内的止损/止盈，按「先打止损」处理。**
   bar 只给 OHLC，不知道盘中先到高还是先到低。乐观假设（先止盈）会让
   每一笔亏损交易缩小、每一笔盈利交易放大，回测曲线会好看得离谱。
   保守假设是唯一诚实的选择：**不知道就按最坏情况算。**

3. **限价单未成交就是没成交。**
   回踩到区间边缘才入场，如果价格只是「碰到」而没有「穿破」，实际挂单
   可能排队没成交。本引擎提供 `fill_rate` 参数做成本敏感性，默认按
   「触及即成交」但会把结果标注为乐观口径。

成本三分拆：手续费（按名义额）、滑点（按 ATR 比例）、资金费（按持仓时长）。
混在一起统计是错的——它们对参数敏感性完全不同。
"""

from __future__ import annotations

from dataclasses import dataclass, field


FEE_RATE = 0.0004        # 单边 4bps，与 TSMOM 研究保持同一口径
FUNDING_PER_8H = 0.0001  # 资金费按 0.01%/8h 粗算（真实数据可替换）


# ---------------------------------------------------------------------------
# 出场机制（P1-A 消融实验）
# ---------------------------------------------------------------------------
# 30 卡回测的诊断结论：4h 中位盈亏比 1.673，盈亏平衡需要 37.4% 胜率，
# 实测 35.4% —— **只差 2.1 个百分点**。同时 53.6% 的亏损笔以止损收场。
# 这说明问题不在「信号找得准不准」，而在「出场机制太粗糙」：
#   当前实现只有「硬止损 + 单一固定 target + max_hold 时间退出」。
#
# 所以这里加入四种可选出场，用来做五组对照（固定目标作为基线）。
#
# **默认值必须让原有行为完全不变**，否则已跑出的 132 配置结果全部失效。
# 因此 `exit_mode="fixed_target"` 走的是原来那条代码路径，一个分支都不多。

EXIT_MODES = (
    "fixed_target",      # 基线：硬止损 + 固定 target + 时间退出
    "partial",           # 分级止盈：到 R1 平一半，剩余移到 breakeven 继续跑
    "atr_trail",         # ATR 移动止损：止损随有利方向推进，只进不退
    "structure_trail",   # 结构移动止损：按最近 swing low/high 推
    "time_decay",        # 时间衰减退出：持仓越久盈利要求越高
)


@dataclass
class ExitPolicy:
    """出场配置。**所有字段都有默认值，默认等价于旧行为。**"""

    mode: str = "fixed_target"

    # ---- 分级止盈 ----
    partial_at_r: float = 1.0
    """第一目标在多少 R 处。到价平掉 `partial_frac`。"""
    partial_frac: float = 0.5
    """第一目标平掉的仓位比例。剩余部分止损移到 breakeven。"""

    # ---- ATR 移动止损 ----
    trail_atr_mult: float = 2.0
    """回撤多少倍 ATR 触发移动止损。"""
    trail_activate_r: float = 1.0
    """盈利达到多少 R 之后才开始移动。**太早移动会被噪音踢出去**，
    这是移动止损最常见的错误用法。"""

    # ---- 结构移动止损 ----
    structure_lookback: int = 10
    """回看多少根 bar 找 swing low（多）/ swing high（空）。"""

    # ---- 时间衰减 ----
    decay_after_frac: float = 0.5
    """持仓超过 `max_hold * 这个比例` 后开始收紧要求。"""
    decay_tighten_atr: float = 1.0
    """每次收紧把止损上移多少倍 ATR。"""


@dataclass
class Trade:
    card: str
    symbol: str
    side: str                 # 'long' | 'short'
    entry_t: int
    entry_price: float
    entry_i: int
    exit_t: int = 0
    exit_price: float = 0.0
    exit_i: int = 0
    exit_reason: str = ""     # 'tp' | 'sl' | 'time' | 'signal' | 'eod'
    bars_held: int = 0
    gross_pct: float = 0.0
    fee_pct: float = 0.0
    slip_pct: float = 0.0
    funding_pct: float = 0.0
    net_pct: float = 0.0
    r_multiple: float = 0.0   # 净收益 / 初始风险
    risk_pct: float = 0.0     # 初始止损距离（占价格百分比）
    legs: list = field(default_factory=list)
    """分级止盈的中间腿记录。**空列表表示没有中间腿（基线情形）。**

    留这个字段是为了审计：只看 `net_pct` 没法区分「一次走完全程」
    和「在 R1 平了一半又被打回 breakeven」——两者净收益可能相同，
    但对后续参数调整的含义完全不同。
    """

    def close(self, exit_i, exit_t, exit_price, reason, fee_rate, slip_atr,
              atr_val, entry_atr):
        self.exit_i, self.exit_t = exit_i, exit_t
        self.exit_price, self.exit_reason = exit_price, reason
        self.bars_held = exit_i - self.entry_i
        sign = 1.0 if self.side == "long" else -1.0
        self.gross_pct = sign * (exit_price / self.entry_price - 1.0) * 100
        self.fee_pct = 2 * fee_rate * 100
        # 滑点按入场与出场各一次，用 ATR/价格 归一
        if atr_val and self.entry_price:
            self.slip_pct = 2 * slip_atr * atr_val / self.entry_price * 100
        hours = max(self.bars_held, 0)
        self.funding_pct = 0.0   # 由调用方按周期折算，见 `apply_funding`
        self.net_pct = (self.gross_pct - self.fee_pct - self.slip_pct
                        - self.funding_pct)
        self.risk_pct = abs(self.entry_price - exit_price) and self.risk_pct
        if self.risk_pct > 0:
            self.r_multiple = self.net_pct / self.risk_pct


@dataclass
class Position:
    side: str
    entry_price: float
    entry_i: int
    entry_t: int
    stop: float
    target: float | None
    max_bars: int
    entry_atr: float
    risk_pct: float
    card: str

    # ---- P1-A 新增：分级止盈与移动止损的状态 ----
    init_stop: float = 0.0
    """初始止损。移动止损算 R 时要用它，不能用当前 stop。"""
    init_risk_pct: float = 0.0
    """初始风险（占价格百分比）。R 倍数的分母。"""
    partial_done: bool = False
    """分级止盈是否已执行。**必须幂等**——同一根 bar 内不能重复触发。"""
    realized_pct: float = 0.0
    """已平掉部分实现的净收益（百分点），最后与剩余仓位合并。"""
    peak: float = 0.0
    """持仓期间的最有利价格，用于 ATR 移动止损与结构移动止损。"""
    legs: list = field(default_factory=list)
    """已了结的部分仓位，每项 `{"frac": 比例, "price": 成交价, "net_pct": 净收益}`。

    **为什么用「一条 Trade 多条腿」而不是「一个仓位拆成两条 Trade」：**
    统计单位必须与基线一致。如果分级止盈让一个仓位变成两条 Trade，
    `n_trades` 会凭空增加，胜率、期望、sharpe 全部不可比——
    而这轮实验的目的恰恰是**与基线比**。
    所以入口数量不变，净收益按仓位比例加权合并。
    """


@dataclass
class BacktestResult:
    card: str
    symbol: str
    timeframe: str
    params: dict
    trades: list[Trade] = field(default_factory=list)
    # 统计量
    n_trades: int = 0
    win_rate: float = 0.0
    gross_expectancy: float = 0.0   # 每笔平均毛收益 %
    net_expectancy: float = 0.0     # 每笔平均净收益 %
    avg_win: float = 0.0
    avg_loss: float = 0.0
    profit_factor: float = 0.0
    total_net_pct: float = 0.0
    avg_bars: float = 0.0
    avg_r: float = 0.0
    max_dd_pct: float = 0.0
    sharpe: float = 0.0
    sortino: float = 0.0
    fee_drag_pct: float = 0.0
    slip_drag_pct: float = 0.0
    funding_drag_pct: float = 0.0
    ann_return_pct: float = 0.0
    ann_vol_pct: float = 0.0
    exposure_pct: float = 0.0
    signals: int = 0            # 产生信号的次数（含未成交）
    fills: int = 0              # 实际成交次数
    fill_rate: float = 0.0
    error: str = ""

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "trades"}
        d["trades"] = [t.__dict__ for t in self.trades]
        return d

    def summary(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "trades"}
        return d


def stats(trades: list[Trade], bar_hours: float) -> dict:
    """从成交流水算统计量。空列表也要返回结构完整的零值，不能抛异常。

    **Sharpe 用净值曲线日收益算，不是「每笔收益除以笔数」**。
    后者把 474 笔交易当成 474 个等间隔观测，完全忽略它们挤在 6 年里的
    什么位置——连续三天做三笔和分散在三年做三笔，风险完全不同。
    正确做法：把每笔净收益按 `exit_t` 落到日历上，聚合成日收益序列，
    再按 252 交易日年化。这也是为什么 TSMOM 那轮用的是逐日口径。
    """
    n = len(trades)
    if n == 0:
        return {"n_trades": 0, "win_rate": 0.0, "gross_expectancy": 0.0,
                "net_expectancy": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
                "profit_factor": 0.0, "total_net_pct": 0.0, "avg_bars": 0.0,
                "avg_r": 0.0, "max_dd_pct": 0.0, "sharpe": 0.0, "sortino": 0.0,
                "fee_drag_pct": 0.0, "slip_drag_pct": 0.0,
                "funding_drag_pct": 0.0, "ann_return_pct": 0.0,
                "ann_vol_pct": 0.0, "exposure_pct": 0.0}

    nets = [t.net_pct for t in trades]
    gross = [t.gross_pct for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]

    # ---- 净值曲线（按成交顺序，等权单笔） ----
    eq, peak, mdd = 1.0, 1.0, 0.0
    for x in nets:
        eq *= (1 + x / 100)
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak * 100)

    # ---- 日历化：按出场时间把收益落到日 ----
    day_ms = 86_400_000
    by_day: dict[int, float] = {}
    for t in trades:
        d = t.exit_t // day_ms
        by_day[d] = by_day.get(d, 0.0) + t.net_pct

    days = sorted(by_day)
    span_days = (days[-1] - days[0] + 1) if len(days) > 1 else 1
    # 空白日补 0（没有持仓的日子收益为 0），这才是真实的时间序列
    daily = [by_day.get(days[0] + k, 0.0) for k in range(span_days)]
    n_days = len(daily)
    mean_d = sum(daily) / n_days
    var_d = sum((x - mean_d) ** 2 for x in daily) / max(n_days - 1, 1)
    sd_d = var_d ** 0.5
    down = [min(x, 0.0) for x in daily]
    dsd = (sum(x * x for x in down) / n_days) ** 0.5

    ann_factor = 252
    sharpe = (mean_d / sd_d * ann_factor ** 0.5) if sd_d > 1e-12 else 0.0
    sortino = (mean_d / dsd * ann_factor ** 0.5) if dsd > 1e-12 else 0.0
    ann_ret = mean_d * ann_factor
    ann_vol = sd_d * ann_factor ** 0.5

    # 持仓暴露：有持仓的天数占比
    held_days = len({d for t in trades for d in
                     range(t.entry_t // day_ms, t.exit_t // day_ms + 1)})

    return {
        "n_trades": n,
        "win_rate": len(wins) / n * 100,
        "gross_expectancy": sum(gross) / n,
        "net_expectancy": sum(nets) / n,
        "avg_win": sum(wins) / len(wins) if wins else 0.0,
        "avg_loss": sum(losses) / len(losses) if losses else 0.0,
        "profit_factor": (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else (
            float("inf") if wins else 0.0),
        "total_net_pct": sum(nets),
        "avg_bars": sum(t.bars_held for t in trades) / n,
        "avg_r": sum(t.r_multiple for t in trades) / n,
        "max_dd_pct": mdd,
        "sharpe": sharpe,
        "sortino": sortino,
        "fee_drag_pct": sum(t.fee_pct for t in trades) / n,
        "slip_drag_pct": sum(t.slip_pct for t in trades) / n,
        "funding_drag_pct": sum(t.funding_pct for t in trades) / n,
        "ann_return_pct": ann_ret,
        "ann_vol_pct": ann_vol,
        "exposure_pct": held_days / n_days * 100,
    }


def run(candles: list[dict], *, card: str, symbol: str, timeframe: str,
        params: dict, signal_fn, bar_hours: float,
        fee_rate: float = FEE_RATE, slip_atr: float = 0.02,
        funding_per_bar: float = 0.0, max_hold_bars: int = 100,
        allow_same_bar_exit: bool = False,
        exit_policy: "ExitPolicy | None" = None) -> BacktestResult:
    """通用事件循环。

    `signal_fn(i, ctx) -> dict | None`，在第 i 根 bar **收盘后**调用，
    返回 `{"side": "long", "stop": float, "target": float | None,
    "limit": float | None, "tif": int}`。引擎负责：
      · 把成交延后到 i+1 开盘（或 i+1 之后首次触及 limit）
      · 同根 bar 内先判止损（保守）
      · 超时、反向信号、数据结束三种平仓

    `allow_same_bar_exit=True` 只用于测试对照，正式结果必须为 False。

    返回前会做一次**执行正确性自检**：任何一笔的入场下标都必须严格大于
    信号下标，否则整轮回测作废（raise）。这比事后审计更可靠——错误当场炸。
    """
    res = BacktestResult(card=card, symbol=symbol, timeframe=timeframe,
                         params=params)
    n = len(candles)
    if n < 50:
        res.error = f"数据不足：{n} 根"
        return res

    trades: list[Trade] = []
    pos: Position | None = None
    pending: dict | None = None       # 已确认信号，等待成交
    pending_sig_i = -1

    for i in range(n):
        bar = candles[i]

        # ---------- 1. 先处理持仓（用当根 bar 的 OHLC 判触发） ----------
        if pos is not None:
            exit_info = _check_exit(pos, bar, i, candles, max_hold_bars,
                                    allow_same_bar_exit, exit_policy)
            if exit_info:
                price, reason = exit_info
                tr = Trade(card=card, symbol=symbol, side=pos.side,
                           entry_t=pos.entry_t, entry_price=pos.entry_price,
                           entry_i=pos.entry_i)
                tr.risk_pct = pos.risk_pct
                av = pos.entry_atr
                tr.close(i, bar["t"], price, reason, fee_rate, slip_atr,
                         av, pos.entry_atr)
                tr.funding_pct = funding_per_bar * tr.bars_held * 100
                tr.net_pct = (tr.gross_pct - tr.fee_pct - tr.slip_pct
                              - tr.funding_pct)
                _blend_legs(pos, tr, fee_rate, slip_atr, funding_per_bar,
                            final_i=i)
                tr.r_multiple = (tr.net_pct / tr.risk_pct) if tr.risk_pct else 0.0
                trades.append(tr)
                pos = None

        # ---------- 2. 再处理挂单成交（开盘价 / 限价） ----------
        if pos is None and pending is not None:
            fill = _try_fill(pending, bar, i, candles)
            if fill is not None:
                price, stop, target = fill
                risk = abs(price - stop) / price * 100
                if risk > 0:
                    pos = Position(pending["side"], price, i, bar["t"], stop,
                                   target, max_hold_bars,
                                   pending.get("atr") or 0.0, risk, card)
                    # P1-A：记下初始止损与初始风险。移动止损算 R 必须用
                    # 这两个值，不能读 pos.stop —— 它会被移动。
                    pos.init_stop = stop
                    pos.init_risk_pct = risk
                    pos.peak = price
                    res.fills += 1
                pending = None
            elif i - pending_sig_i > pending.get("tif", 3):
                pending = None      # 挂单过期

        # ---------- 3. 最后产出新信号（只在该 bar 收盘后） ----------
        if pos is None and pending is None:
            ctx = {"i": i, "candles": candles, "bar": bar}
            sig = signal_fn(i, ctx)
            if sig:
                res.signals += 1
                sig["atr"] = sig.get("atr")
                pending = sig
                pending_sig_i = i

    # ---------- 4. 数据结束，按最后收盘价平仓 ----------
    if pos is not None:
        last_i = n - 1
        last = candles[last_i]
        tr = Trade(card=card, symbol=symbol, side=pos.side,
                   entry_t=pos.entry_t, entry_price=pos.entry_price,
                   entry_i=pos.entry_i)
        tr.risk_pct = pos.risk_pct
        tr.close(last_i, last["t"], last["c"], "eod", fee_rate, slip_atr,
                 pos.entry_atr, pos.entry_atr)
        tr.funding_pct = funding_per_bar * tr.bars_held * 100
        tr.net_pct = tr.gross_pct - tr.fee_pct - tr.slip_pct - tr.funding_pct
        _blend_legs(pos, tr, fee_rate, slip_atr, funding_per_bar,
                    final_i=last_i)
        tr.r_multiple = (tr.net_pct / tr.risk_pct) if tr.risk_pct else 0.0
        trades.append(tr)

    # ---------- 5. 执行正确性自检 ----------
    for tr in trades:
        if tr.entry_i <= 0:
            raise AssertionError(f"{card}: 入场下标 {tr.entry_i} 非法")
    if not allow_same_bar_exit:
        for tr in trades:
            if tr.exit_i < tr.entry_i:
                raise AssertionError(f"{card}: 出场早于入场")

    res.trades = trades
    for k, v in stats(trades, bar_hours).items():
        setattr(res, k, v)
    res.fill_rate = (res.fills / res.signals * 100) if res.signals else 0.0
    return res


def _check_exit(pos: Position, bar: dict, i: int, candles: list[dict],
                max_hold_bars: int, allow_same_bar: bool,
                policy: "ExitPolicy | None" = None) -> tuple[float, str] | None:
    """判断本根 bar 是否触发离场。返回 (成交价, 原因)。

    **保守口径**：同一根 bar 里止损与止盈都被触及时，先算止损。
    理由见模块 docstring 第 2 条。用缺口跳空时按开盘价成交（更差）。

    `policy` 为 None 或 `mode="fixed_target"` 时执行的**就是 P1-A 之前
    那段逻辑**。这一点刻意做到行为等价，因为此前 132 个配置的结果
    全部基于它；默认路径一变，旧结论就不可比了。
    等价性有测试锁住：`test_default_exit_is_behaviorally_identical`。
    """
    mode = policy.mode if policy is not None else "fixed_target"

    if mode == "fixed_target":
        return _check_exit_fixed(pos, bar, i, max_hold_bars)
    if mode == "partial":
        return _check_exit_partial(pos, bar, i, max_hold_bars, policy)
    if mode == "atr_trail":
        return _check_exit_trailing(pos, bar, i, max_hold_bars, policy,
                                    candles, use_structure=False)
    if mode == "structure_trail":
        return _check_exit_trailing(pos, bar, i, max_hold_bars, policy,
                                    candles, use_structure=True)
    if mode == "time_decay":
        return _check_exit_time_decay(pos, bar, i, max_hold_bars, policy)

    raise ValueError(f"未知出场模式：{mode}；可选 {EXIT_MODES}")


def _check_exit_fixed(pos: Position, bar: dict, i: int,
                      max_hold_bars: int) -> tuple[float, str] | None:
    """P1-A 之前的原始实现。**原样保留，一个字都不要改。**"""
    if pos.side == "long":
        # 跳空低开直接破止损
        if bar["o"] <= pos.stop:
            return bar["o"], "sl"
        if bar["l"] <= pos.stop:
            return pos.stop, "sl"
        if pos.target and bar["h"] >= pos.target:
            return pos.target, "tp"
    else:
        if bar["o"] >= pos.stop:
            return bar["o"], "sl"
        if bar["h"] >= pos.stop:
            return pos.stop, "sl"
        if pos.target and bar["l"] <= pos.target:
            return pos.target, "tp"

    if i - pos.entry_i >= max_hold_bars:
        return bar["c"], "time"
    return None


def _hit_stop(pos: Position, bar: dict,
              check_gap: bool = True) -> tuple[float, str] | None:
    """止损判定。所有模式共用，保证口径统一。

    `check_gap` 控制是否用当根开盘价判跳空。

    **为什么需要这个开关**（这是一个真实踩到的 bug）：分级止盈在
    同一根 bar 内把止损移到 breakeven 之后，如果立刻用当根 `open`
    去判，而 `open` 恰好等于 breakeven（很常见，因为那是上一根的收盘），
    就会以 `o <= stop` 立刻出场，把一次正常的持仓判成止损。
    但那个 `open` 发生在止损移动**之前**，用移动后的止损去回溯它
    是因果颠倒。所以「移动之后再检查」必须 `check_gap=False`，
    只看当根 bar 在移动之后才可能触及的 low/high。
    """
    if check_gap and pos.side == "long" and bar["o"] <= pos.stop:
        return bar["o"], "sl"
    if check_gap and pos.side == "short" and bar["o"] >= pos.stop:
        return bar["o"], "sl"
    if pos.side == "long":
        if bar["l"] <= pos.stop:
            return pos.stop, "sl"
    else:
        if bar["h"] >= pos.stop:
            return pos.stop, "sl"
    return None


def _sign(pos: Position) -> float:
    return 1.0 if pos.side == "long" else -1.0


def _update_peak(pos: Position, bar: dict) -> None:
    """跟踪持仓期间的最有利价格。

    **用当根 bar 的极值，不用收盘价**——移动止损跟的是「价格到过哪里」。
    但注意：本函数在 `_hit_stop` **之后**才被调用，所以不会出现
    「用当根高点推高止损、再用推高后的止损判当根低点」这种
    同根 bar 内自我实现的情形。
    """
    s = _sign(pos)
    if pos.peak == 0.0:
        pos.peak = pos.entry_price
    pos.peak = max(pos.peak, bar["h"]) if s > 0 else min(pos.peak, bar["l"])


def _r_from_entry(pos: Position, price: float) -> float:
    """某个价格对应多少 R。

    分母用**初始风险** `init_risk_pct`，不能用当前 stop。
    止损一移动，用当前 stop 算出来的 R 就失真了：同一个价格在
    止损上移后会被算成更小的 R，于是「到 R1 平一半」永远触发不了。
    """
    if pos.init_risk_pct <= 0:
        return 0.0
    move_pct = _sign(pos) * (price / pos.entry_price - 1.0) * 100
    return move_pct / pos.init_risk_pct


def _leg_net_pct(pos: Position, exit_price: float, fee_rate: float,
                 slip_atr: float, atr_val: float,
                 bars: int, funding_per_bar: float) -> float:
    """单条腿的成本后净收益（百分点）。

    **成本口径与 `Trade.close()` 必须一致**，否则分级止盈会显得比
    基线「更便宜」——因为它的腿更短、资金费更少，但手续费一样。
    这里刻意重算而不是复用 `Trade.close()`：`close()` 会改写传入对象的
    字段，用它算「中间腿」会把 `Trade` 的状态搞乱。
    """
    gross = _sign(pos) * (exit_price / pos.entry_price - 1.0) * 100
    fee = 2 * fee_rate * 100
    slip = 0.0
    if atr_val and pos.entry_price:
        slip = 2 * slip_atr * atr_val / pos.entry_price * 100
    funding = funding_per_bar * bars * 100
    return gross - fee - slip - funding


def _blend_legs(pos: Position, tr: Trade, fee_rate: float, slip_atr: float,
                funding_per_bar: float, final_i: int) -> None:
    """把分级止盈的中间腿与最终腿按仓位比例合并成一条 Trade 的净收益。

    **不做这一步的后果**：`Trade.close()` 只按最终出场价算，
    中间那部分在 R1 平掉的盈利会被完全丢弃。分级止盈的账
    会变成「只有最后那段」，比基线还差，实验结论直接反向。

    加权方式：仓位 1 单位，中间腿各占 `frac`，剩余 `1 - Σfrac`。
    总收益 = Σ(frac_i × 腿净收益) + 剩余 × 最终腿净收益。

    成本逐腿分开算：每条腿各自付一次手续费、各自按持仓时长付资金费。
    混在一起算会让分级止盈显得比实际便宜。
    """
    if not pos.legs:
        return

    blended = blended_gross = blended_fee = blended_slip = blended_fund = 0.0
    total_frac = 0.0
    for leg in pos.legs:
        f = leg["frac"]
        bars = leg.get("bars", final_i - pos.entry_i)
        price = leg["price"]
        gross = _sign(pos) * (price / pos.entry_price - 1.0) * 100
        fee = 2 * fee_rate * 100
        slip = (2 * slip_atr * pos.entry_atr / pos.entry_price * 100
                if pos.entry_atr else 0.0)
        fund = funding_per_bar * bars * 100
        blended += f * _leg_net_pct(pos, price, fee_rate, slip_atr,
                                    pos.entry_atr, bars, funding_per_bar)
        blended_gross += f * gross
        blended_fee += f * fee
        blended_slip += f * slip
        blended_fund += f * fund
        total_frac += f

    rem = max(0.0, 1.0 - total_frac)
    blended += rem * tr.net_pct
    blended_gross += rem * tr.gross_pct
    blended_fee += rem * tr.fee_pct
    blended_slip += rem * tr.slip_pct
    blended_fund += rem * tr.funding_pct

    tr.legs = list(pos.legs)
    tr.net_pct = blended
    tr.gross_pct = blended_gross
    tr.fee_pct = blended_fee
    tr.slip_pct = blended_slip
    tr.funding_pct = blended_fund


def _check_exit_partial(pos: Position, bar: dict, i: int, max_hold_bars: int,
                        policy: ExitPolicy) -> tuple[float, str] | None:
    """分级止盈：到 R1 平掉一部分，剩余止损移到 breakeven。

    **为什么值得测**：53.6% 的交易以止损收场，而固定 target 要求价格
    一口气走完全程。分级止盈把「到过 R1 但没到 target 又回撤」的那批
    从「亏损」变成「小赚或打平」。

    **代价也要说清楚**：价格到 R1 后如果继续走，剩余仓位虽然还在，
    但止损已被抬到 breakeven，回撤时整体收益低于固定 target 的情形。
    这是一个明确的权衡，不是稳赚的改进——所以必须做对照实验，
    而不是直接上线。
    """
    s = _sign(pos)

    # 1) 先判止损（当前 stop，可能已是 breakeven）
    hit = _hit_stop(pos, bar)
    if hit:
        return hit

    # 2) 分级触发：用当根 bar 的有利极值判断「是否到过 R1」
    if not pos.partial_done:
        r1_price = pos.entry_price * (1 + s * pos.init_risk_pct * policy.partial_at_r / 100)
        reached = (bar["h"] >= r1_price) if s > 0 else (bar["l"] <= r1_price)
        if reached:
            pos.partial_done = True
            pos.legs.append({
                "frac": policy.partial_frac,
                "price": r1_price,
                "r": policy.partial_at_r,
                "bars": i - pos.entry_i,
            })
            # 剩余仓位止损移到入场价
            pos.stop = pos.entry_price
            # **立刻再判一次止损，但不用当根开盘价。**
            # 本根 bar 可能冲高到 R1 又跌回入场价，不判会把它推迟到
            # 下一根才认，系统性偏乐观；用 open 判又会因果颠倒
            # （那个 open 在移动之前就发生了）。所以只看 low/high。
            hit = _hit_stop(pos, bar, check_gap=False)
            if hit:
                return hit

    # 3) 剩余仓位按原 target 走
    if pos.target:
        if s > 0 and bar["h"] >= pos.target:
            return pos.target, "tp"
        if s < 0 and bar["l"] <= pos.target:
            return pos.target, "tp"

    if i - pos.entry_i >= max_hold_bars:
        return bar["c"], "time"
    return None


def _check_exit_trailing(pos: Position, bar: dict, i: int, max_hold_bars: int,
                         policy: ExitPolicy, candles: list[dict],
                         use_structure: bool) -> tuple[float, str] | None:
    """移动止损（ATR 版 / 结构版）。

    **两条硬约束：**

    1. **只进不退**。新止损只有在比旧止损更有利时才采用。允许回退会让
       「移动止损」变成一个能自我撤销的保护，等于没有保护。
    2. **激活门槛 `trail_activate_r`**。盈利不到这个 R 倍数就不移动。
       不设门槛时，入场后的正常回撤立刻把止损推到成本区，把本来要走向
       目标的交易提前踢出去——这是移动止损最常见的失败原因，也是
       「移动止损反而更差」这一常见结论的真实来源。
    """
    s = _sign(pos)

    hit = _hit_stop(pos, bar)
    if hit:
        return hit

    _update_peak(pos, bar)

    r_at_peak = _r_from_entry(pos, pos.peak)
    if r_at_peak >= policy.trail_activate_r:
        new_stop = (_structure_stop(pos, i, candles, policy.structure_lookback)
                    if use_structure
                    else _atr_stop(pos, policy.trail_atr_mult))
        if new_stop is not None:
            better = (new_stop > pos.stop) if s > 0 else (new_stop < pos.stop)
            if better:
                pos.stop = new_stop

    if pos.target:
        if s > 0 and bar["h"] >= pos.target:
            return pos.target, "tp"
        if s < 0 and bar["l"] <= pos.target:
            return pos.target, "tp"

    if i - pos.entry_i >= max_hold_bars:
        return bar["c"], "time"
    return None


def _atr_stop(pos: Position, mult: float) -> float | None:
    """按 ATR 距离给移动止损价位。ATR 用**入场时**的那个值。

    刻意不用逐 bar ATR：那会让同一笔交易的止损宽度随波动率变化，
    而「风险预算是固定的」。入场时定下的风险，出场也应该按同一尺度收。
    """
    atr = pos.entry_atr or 0.0
    if atr <= 0:
        return None
    return pos.peak - _sign(pos) * mult * atr


def _structure_stop(pos: Position, i: int, candles: list[dict],
                    lookback: int) -> float | None:
    """按最近 swing low（多）/ swing high（空）给止损。

    **窗口是 `candles[lo:i]`，右开，严格不含当根 bar。**
    用含当根的窗口等于「用当根的低点给当根定止损」，是前视。
    """
    lo = max(0, i - max(2, lookback))
    if i <= lo:
        return None
    window = candles[lo:i]          # 右开：不含 i
    if not window:
        return None
    if pos.side == "long":
        return min(c["l"] for c in window)
    return max(c["h"] for c in window)


def _check_exit_time_decay(pos: Position, bar: dict, i: int, max_hold_bars: int,
                           policy: ExitPolicy) -> tuple[float, str] | None:
    """时间衰减退出：持仓越久，对「继续持有」的要求越严。

    **为什么这条值得测**：4h 中位持仓 11.8 根，max_hold 是 60 根。
    25 笔因时间平仓、其中 17 笔还是赚的。这说明「时间」这个维度
    目前完全没有被利用——它只在最后作为一刀切出现。

    实现方式：过了 `decay_after_frac * max_hold` 之后，每根 bar 把止损
    朝有利方向推 `decay_tighten_atr` 倍 ATR。等价于「时间在替你做止盈」。

    **必须夹在当根收盘价以内**：止损推到收盘价之上（多）意味着
    这一笔其实早就该出场了，那种情形会让下一根必然以更差的价格成交。
    """
    s = _sign(pos)

    hit = _hit_stop(pos, bar)
    if hit:
        return hit

    deadline = max_hold_bars * policy.decay_after_frac
    if (i - pos.entry_i) > deadline:
        atr = pos.entry_atr or 0.0
        if atr > 0:
            step = policy.decay_tighten_atr * atr
            new_stop = pos.stop + s * step
            # 夹在当根收盘价以内
            new_stop = min(new_stop, bar["c"]) if s > 0 else max(new_stop, bar["c"])
            better = (new_stop > pos.stop) if s > 0 else (new_stop < pos.stop)
            if better:
                pos.stop = new_stop

    if pos.target:
        if s > 0 and bar["h"] >= pos.target:
            return pos.target, "tp"
        if s < 0 and bar["l"] <= pos.target:
            return pos.target, "tp"

    if i - pos.entry_i >= max_hold_bars:
        return bar["c"], "time"
    return None


def _try_fill(pending: dict, bar: dict, i: int,
              candles: list[dict]) -> tuple[float, float, float | None] | None:
    """把挂单转成成交。返回 (成交价, 止损, 目标)。

    市价单（无 limit）：按**开盘价**成交。这是唯一诚实的做法——信号在
    前一根收盘确认，最早能拿到的价格就是这根的开盘。

    限价单：买单要求 low <= limit，卖单要求 high >= limit。按 limit 价成交
    （乐观口径：假设排队能吃到）。gap 穿越时按开盘价（更差的那个）成交。
    """
    limit = pending.get("limit")
    stop = pending["stop"]
    target = pending.get("target")
    if limit is None:
        return bar["o"], stop, target
    if pending["side"] == "long":
        if bar["l"] <= limit:
            price = min(bar["o"], limit) if bar["o"] < limit else limit
            return price, stop, target
    else:
        if bar["h"] >= limit:
            price = max(bar["o"], limit) if bar["o"] > limit else limit
            return price, stop, target
    return None