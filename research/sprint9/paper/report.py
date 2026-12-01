"""资金曲线、回撤、暴露、归因。

报告的职责不是「把数字说得好看」，而是**让每个数字都能被追溯**。

归因按这个恒等式拆：

    终值 − 100 = 价格损益 + 资金费 − 手续费

三项必须能对上账，对不上就说明框架有未记录的现金漏损。这条恒等式是
`always_flat == 100.00` 之外的第二个自检——前者查「什么都没发生时钱有没
有变」，后者查「有成交时钱是不是被记全了」。

回撤用**逐 bar 权益**算，不用日收益累乘：100U 的账户里，一笔 6U 的
最小下单量就可能让权益跳 6%，按收盘价连乘会把这种跳变抹平。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .runner import RunResult


def max_drawdown(curve: list[float]) -> tuple[float, int, int]:
    """返回 (最大回撤比例, 峰值 index, 谷值 index)。回撤为负数或 0。"""
    peak = -math.inf
    peak_i = 0
    mdd = 0.0
    best_peak_i = best_trough_i = 0
    for k, v in enumerate(curve):
        if v > peak:
            peak = v
            peak_i = k
        if peak > 0:
            dd = v / peak - 1.0
            if dd < mdd:
                mdd = dd
                best_peak_i, best_trough_i = peak_i, k
    return mdd, best_peak_i, best_trough_i


def _annualize(total_ret: float, n_bars: int, bars_per_year: float) -> float:
    if n_bars <= 1 or total_ret <= -1.0:
        return 0.0
    years = n_bars / bars_per_year
    if years <= 0:
        return 0.0
    return (1.0 + total_ret) ** (1.0 / years) - 1.0


@dataclass
class Report:
    strategy: str
    symbol: str
    n_bars: int
    final_equity: float
    total_return_pct: float
    max_drawdown_pct: float
    mdd_peak_ts: int
    mdd_trough_ts: int
    avg_exposure: float
    max_exposure: float
    time_in_market_pct: float
    n_fills: int
    n_rejects: int
    reject_by_code: dict[str, int]
    fees: float
    funding: float
    gross_pnl: float
    turnover_x: float
    sharpe: float | None
    ann_return_pct: float

    def to_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "symbol": self.symbol,
            "n_bars": self.n_bars,
            "final_equity": round(self.final_equity, 8),
            "total_return_pct": round(self.total_return_pct, 6),
            "max_drawdown_pct": round(self.max_drawdown_pct, 6),
            "mdd_peak_ts": self.mdd_peak_ts,
            "mdd_trough_ts": self.mdd_trough_ts,
            "avg_exposure": round(self.avg_exposure, 6),
            "max_exposure": round(self.max_exposure, 6),
            "time_in_market_pct": round(self.time_in_market_pct, 4),
            "n_fills": self.n_fills,
            "n_rejects": self.n_rejects,
            "reject_by_code": self.reject_by_code,
            "fees": round(self.fees, 8),
            "funding": round(self.funding, 8),
            "gross_pnl": round(self.gross_pnl, 8),
            "turnover_x": round(self.turnover_x, 4),
            "sharpe": None if self.sharpe is None else round(self.sharpe, 4),
            "ann_return_pct": round(self.ann_return_pct, 4),
        }


def build_report(res: RunResult, *, bars_per_year: float = 365.0) -> Report:
    curve = [pt["equity"] for pt in res.equity_curve]
    if not curve:
        curve = [res.final_equity]

    mdd, peak_i, trough_i = max_drawdown(curve)

    expo = [pt["exposure_ratio"] for pt in res.equity_curve] or [0.0]
    avg_expo = sum(expo) / len(expo)
    max_expo = max(expo)
    in_mkt = sum(1 for e in expo if e > 1e-9) / len(expo)

    fees = res.fees_paid
    funding = 0.0                      # 现货，无资金费；字段留给永续
    gross = res.final_equity - res.initial_cash + fees + funding

    notional = sum(f.notional for f in res.fills) or 0.0
    turnover = notional / res.initial_cash if res.initial_cash else 0.0

    rets = [r for r in res.daily_return if r is not None]
    sharpe: float | None = None
    if len(rets) >= 20:
        mu = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1))
        if sd > 1e-12:
            sharpe = mu / sd * math.sqrt(bars_per_year)

    total_ret = res.final_equity / res.initial_cash - 1.0
    ann = _annualize(total_ret, res.n_bars, bars_per_year)

    return Report(
        strategy=res.strategy, symbol=res.symbol, n_bars=res.n_bars,
        final_equity=res.final_equity,
        total_return_pct=total_ret * 100.0,
        max_drawdown_pct=mdd * 100.0,
        mdd_peak_ts=res.equity_curve[peak_i]["ts"] if res.equity_curve else 0,
        mdd_trough_ts=res.equity_curve[trough_i]["ts"] if res.equity_curve else 0,
        avg_exposure=avg_expo, max_exposure=max_expo,
        time_in_market_pct=in_mkt * 100.0,
        n_fills=res.n_fills, n_rejects=res.n_rejects,
        reject_by_code=res.reject_by_code,
        fees=fees, funding=funding, gross_pnl=gross,
        turnover_x=turnover, sharpe=sharpe,
        ann_return_pct=ann * 100.0,
    )
