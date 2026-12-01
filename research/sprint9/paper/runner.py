"""回放循环 + 全量记录 + 数据质量闸。

## 三件事，按重要性排序

### 1. 不给未来信息

每一根 bar 只把 `bars[:i+1]` 交给策略，并且 `len(window) == i+1` 是硬断言。
这不是「约定」，是运行时检查：如果哪天有人改成传整个序列，这里会立刻抛错。

两种成交口径，本框架都实现，但**默认用更朴素的那个**：

* `close`     —— 信号在 bar i 收盘算出，成交也在 bar i 收盘。
                 这是任务书要求的「首日收盘买、末日收盘卖」，也是
                 `always_long` 能被手算复核的前提。代价是它略微乐观
                 （同一根收盘价既做决策又做成交）。
* `next_open` —— 信号在 bar i 收盘算出，成交在 bar i+1 开盘。
                 与 `research/tsmom/signals.py` 的口径一致，更保守，
                 但中间的隔夜跳空是真实成本。

对照策略用 `close`（因为要手算），真实策略上线前必须用 `next_open`
再跑一遍，两者差异就是「决策到成交」的隐性成本。

### 2. 数据坏了就不交易

日线数据会有缺口、重复、价格为零、`h < l` 这类问题。这里的处理原则是：

* **不修补**（把 c 夹进 [l,h] 会让坏数据看起来正常）
* **不交易**（坏 bar 上算出的一切信号都不可信）
* **不打乱账**（持仓原样保留，估值沿用最后一个有效价）
* **记录在案**（`anomalies` 列表，带 index 与代码）

任务书要求「数据异常默认 HOLD」——就是这个意思：不是清仓，是**不动**。

### 3. 记录全部

成交、拒单、异常、逐 bar 权益。资金费本轮无（现货），但字段留着，
以后接永续不用改结构。
"""

from __future__ import annotations

import csv
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .account import Account, INITIAL_CASH
from .broker import Broker, Fill, Reject, VenueSpec, BINANCE_SPOT_BTCUSDT
from .strategy import Bar, Strategy


# --------------------------------------------------------------------------
# 数据读取与体检
# --------------------------------------------------------------------------

def load_bars(path: str | Path) -> list[Bar]:
    """读 `t,o,h,l,c,v`。只解析，不清洗——清洗会掩盖数据问题。"""
    rows: list[Bar] = []
    with Path(path).open(newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            rows.append(Bar(t=int(r["t"]), o=float(r["o"]), h=float(r["h"]),
                            l=float(r["l"]), c=float(r["c"]),
                            v=float(r.get("v") or 0)))
    rows.sort(key=lambda b: b.t)
    return rows


# 异常代码
A_NON_MONOTONIC = "NON_MONOTONIC"
A_DUPLICATE_TS = "DUPLICATE_TS"
A_GAP = "GAP"
A_BAD_PRICE = "BAD_PRICE"


def check_bars(bars: Sequence[Bar],
               expected_interval_ms: int | None = None) -> dict[int, list[str]]:
    """逐 bar 体检，返回 `{index: [异常代码, ...]}`。

    只标记有问题的 bar，不改数据。`GAP` 标在**缺口之后的那根**上
    （也就是「这一根之前少了一段」），因为无法交易的是那根之后的决策。
    """
    issues: dict[int, list[str]] = {}
    if not bars:
        return issues

    diffs = [bars[k].t - bars[k - 1].t for k in range(1, len(bars)) if
             bars[k].t > bars[k - 1].t]
    interval = expected_interval_ms
    if interval is None and diffs:
        interval = int(statistics.median(diffs))

    seen_ts: set[int] = set()
    for k, b in enumerate(bars):
        codes: list[str] = []
        if not b.price_ok():
            codes.append(A_BAD_PRICE)
        if b.t in seen_ts:
            codes.append(A_DUPLICATE_TS)
        seen_ts.add(b.t)
        if k > 0:
            if b.t <= bars[k - 1].t:
                codes.append(A_NON_MONOTONIC)
            elif interval and b.t - bars[k - 1].t > 1.5 * interval:
                codes.append(A_GAP)
        if codes:
            issues[k] = codes
    return issues


# --------------------------------------------------------------------------
# 运行结果
# --------------------------------------------------------------------------

@dataclass
class RunResult:
    strategy: str
    symbol: str
    fill_mode: str
    n_bars: int = 0
    start_ts: int = 0
    end_ts: int = 0
    initial_cash: float = INITIAL_CASH
    final_equity: float = INITIAL_CASH
    fills: list[Fill] = field(default_factory=list)
    rejects: list[Reject] = field(default_factory=list)
    anomalies: list[dict] = field(default_factory=list)
    equity_curve: list[dict] = field(default_factory=list)
    daily_return: list[float] = field(default_factory=list)
    final_snapshot: dict = field(default_factory=dict)
    note: str = ""

    # ---- 便捷统计 ----

    @property
    def n_fills(self) -> int:
        return len(self.fills)

    @property
    def n_rejects(self) -> int:
        return len(self.rejects)

    @property
    def fees_paid(self) -> float:
        return sum(f.fee for f in self.fills)

    @property
    def total_return_pct(self) -> float:
        return (self.final_equity / self.initial_cash - 1.0) * 100.0

    @property
    def reject_by_code(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.rejects:
            out[r.code] = out.get(r.code, 0) + 1
        return out

    def to_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "symbol": self.symbol,
            "fill_mode": self.fill_mode,
            "n_bars": self.n_bars,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "initial_cash": self.initial_cash,
            "final_equity": round(self.final_equity, 8),
            "total_return_pct": round(self.total_return_pct, 6),
            "n_fills": self.n_fills,
            "n_rejects": self.n_rejects,
            "reject_by_code": self.reject_by_code,
            "fees_paid": round(self.fees_paid, 8),
            "n_anomalies": len(self.anomalies),
            "fills": [f.to_dict() for f in self.fills],
            "rejects": [r.to_dict() for r in self.rejects],
            "anomalies": self.anomalies,
            "final_snapshot": self.final_snapshot,
            "note": self.note,
        }


# --------------------------------------------------------------------------
# 回放
# --------------------------------------------------------------------------

class Runner:
    """串行回放。一次只跑一个策略、一个标的。

    不做多标的组合：本轮没有任何策略有资格上模拟盘，多标的只会
    增加「框架正确性」的验证面积，不增加信息量。
    """

    def __init__(self, symbol: str,
                 venue: VenueSpec | None = None,
                 *,
                 fill_mode: str = "close",
                 expected_interval_ms: int | None = None,
                 liquidate_at_end: bool = True) -> None:
        assert fill_mode in ("close", "next_open"), f"未知 fill_mode {fill_mode!r}"
        self.symbol = symbol
        self.venue = venue or BINANCE_SPOT_BTCUSDT
        self.fill_mode = fill_mode
        self.expected_interval_ms = expected_interval_ms
        self.liquidate_at_end = liquidate_at_end
        # 逐次运行的收集器，必须是实例属性——类属性会在多次 run 之间串账
        self._fills: list[Fill] = []
        self._rejects: list[Reject] = []

    def run(self, strategy: Strategy, bars: Sequence[Bar]) -> RunResult:
        assert len(bars) >= 2, "至少需要 2 根 bar"

        account = Account()
        broker = Broker(venue=self.venue)
        issues = check_bars(bars, self.expected_interval_ms)

        res = RunResult(strategy=getattr(strategy, "name", type(strategy).__name__),
                        symbol=self.symbol, fill_mode=self.fill_mode,
                        n_bars=len(bars), start_ts=bars[0].t, end_ts=bars[-1].t)

        target_weight: float = 0.0     # 当前目标权重（None 时保持不变）
        pending_weight: float | None = None   # next_open 模式下待执行的目标
        last_valid_close: float | None = None

        for i, bar in enumerate(bars):
            # ---- 1. 无未来信息：只给 bars[:i+1] ----
            window = tuple(bars[:i + 1])
            assert len(window) == i + 1, (
                f"窗口长度 {len(window)} != i+1={i + 1}，存在前视风险"
            )

            # ---- 2. 数据体检 ----
            codes = issues.get(i, [])
            if codes:
                res.anomalies.append({"index": i, "ts": bar.t, "codes": codes,
                                      "action": "skip_orders"})

            price_ok = bar.price_ok()
            px = bar.c if price_ok else last_valid_close
            if price_ok:
                last_valid_close = bar.c

            # ---- 3. 成交（next_open 模式：执行上一根挂起的目标） ----
            if self.fill_mode == "next_open" and i > 0 and pending_weight is not None:
                if codes:
                    # 换价日数据坏了，宁可不下单
                    res.anomalies[-1]["action"] = "skip_orders(dropped_pending)"
                else:
                    self._rebalance(account, broker, res, pending_weight, bar.o,
                                    bar.t, "entry" if pending_weight > 0 else "exit")
                pending_weight = None

            # ---- 4. 决策 ----
            new_w = strategy.on_bar(i, window)
            if new_w is not None:
                assert 0.0 <= new_w <= 1.0 + 1e-12, (
                    f"{res.strategy} 返回权重 {new_w} 越界（只支持 0..1 现货多头）"
                )
                new_w = min(1.0, max(0.0, float(new_w)))
                changed = abs(new_w - target_weight) > 1e-12
                target_weight = new_w
            else:
                changed = False

            # ---- 5. 成交（close 模式：当根收盘立即执行） ----
            if changed and self.fill_mode == "close":
                if codes and A_BAD_PRICE in codes:
                    res.anomalies[-1]["action"] = "skip_orders(bad_price)"
                elif price_ok:
                    tag = "entry" if target_weight > 0 else "exit"
                    self._rebalance(account, broker, res, target_weight, bar.c,
                                    bar.t, tag)
            elif changed and self.fill_mode == "next_open":
                pending_weight = target_weight

            # ---- 6. 逐 bar 记账 ----
            prices = {self.symbol: px if px is not None else 0.0}
            eq = account.equity(prices) if px is not None else account.cash
            res.equity_curve.append({
                "i": i, "ts": bar.t,
                "equity": round(eq, 8),
                "cash": round(account.cash, 8),
                "qty": round(account.position(self.symbol).qty, 10),
                "price": px,
                "exposure_ratio": round(account.exposure_ratio(prices), 6),
            })
            if i > 0:
                prev = res.equity_curve[-2]["equity"]
                res.daily_return.append(eq / prev - 1.0 if prev else 0.0)

        # ---- 7. 末日清算 ----
        # 「末日收盘卖」是任务书明确要求的，也是 always_long 可手算的前提。
        if self.liquidate_at_end:
            qty = account.position(self.symbol).qty
            if qty > 0 and last_valid_close:
                out = broker.execute(account, self.symbol, 0.0,
                                     last_valid_close, bars[-1].t,
                                     tag="force_close")
                if isinstance(out, Fill):
                    self._fills.append(out)
                elif isinstance(out, Reject):
                    self._rejects.append(out)
                # 清算后回填最后一根权益
                res.equity_curve[-1]["equity"] = round(account.cash, 8)
                res.equity_curve[-1]["cash"] = round(account.cash, 8)
                res.equity_curve[-1]["qty"] = 0.0
                res.equity_curve[-1]["exposure_ratio"] = 0.0

        # ---- 8. 汇总 ----
        res.fills = list(self._fills)
        res.rejects = list(self._rejects)
        res.final_equity = (account.equity({self.symbol: last_valid_close})
                            if last_valid_close else account.cash)
        res.final_snapshot = account.snapshot(
            {self.symbol: last_valid_close} if last_valid_close else {})
        res.note = (f"fill_mode={self.fill_mode}; venue={self.venue.symbol}; "
                    f"fee={self.venue.fee_rate_taker}; "
                    f"slip_bps={self.venue.slippage_bps}; "
                    f"min_qty={self.venue.min_qty}; "
                    f"min_notional={self.venue.min_notional}")
        return res

    # ------------------------------------------------------------------

    def _rebalance(self, account: Account, broker: Broker, res: RunResult,
                   weight: float, price: float, ts: int, tag: str) -> None:
        """把持仓调到目标权重。只有「目标变化」时才调用，所以没有漂移再平衡。"""
        if weight <= 1e-12:
            target_qty = 0.0
        else:
            # 用现金而不是权益做预算上限：宁可少买，不许透支。
            # quantize=False：精确需求直接交给 broker，让它按最小下单量拒单，
            # 而不是在 sizing 阶段就把小额仓位悄悄抹成 0。
            target_qty = broker.buy_qty_for_cash(account.cash, price, weight,
                                                 quantize=False)
        out = broker.execute(account, self.symbol, target_qty, price, ts, tag=tag)
        if isinstance(out, Fill):
            self._fills.append(out)
        elif isinstance(out, Reject):
            self._rejects.append(out)


# --------------------------------------------------------------------------
# 一次性跑多个策略
# --------------------------------------------------------------------------

def run_many(strategies: Sequence[Strategy], bars: Sequence[Bar],
             symbol: str, venue: VenueSpec,
             fill_mode: str = "close") -> list[RunResult]:
    out = []
    for st in strategies:
        out.append(Runner(symbol, venue, fill_mode=fill_mode).run(st, bars))
    return out
