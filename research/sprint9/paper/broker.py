"""撮合与真实约束。

这个模块的唯一职责：把「策略想要的目标仓位」翻译成「真实交易所上会发生
什么」，并且在任何一步不满足约束时**拒绝**，而不是四舍五入成一次漂亮的
成交。

## 为什么拒单比成交重要

模拟盘最容易骗人的地方，是它总是能成交。

100U 买 BTC，价格 60000，`min_qty = 0.0001`（Binance BTCUSDT 的 LOT_SIZE
步长），那么一手最小就是 6U。一个「按权益 2% 建仓」的策略在 100U 上想要
2U 的仓位——这在真实盘上根本下不出去，但在一个不做检查的回测里，它会被
记成 2U 的成交，还顺便赚了钱。

所以这里的规则是：

* 低于 `min_qty` → 拒单，代码 `BELOW_MIN_QTY`
* 低于 `min_notional` → 拒单，代码 `BELOW_MIN_NOTIONAL`
* 现金不够 → 拒单，代码 `INSUFFICIENT_CASH`（不偷偷缩量）
* 现货卖空 → 拒单，代码 `SHORT_NOT_SUPPORTED`

每一次拒单都带 `requested` / `allowed` / `ref_price`，事后能复盘
「如果当时多 3U 就能成交」这类问题。

## 价格精度

`tick_size` 把下单价量化到交易所允许的档位。BTCUSDT 现货 tick = 0.01。
滑点是在量化之前按 bps 施加的（先滑点、再对齐档位），顺序反了会系统性地
低估滑点。

## 费率

`fee_rate_taker = 4bp`，与 `research/strategy_lab/core.py` 的
`FEE_RATE = 0.0004` 一致，保证模拟盘与回测口径可比。手续费按**成交额**
计，不按仓位权益计——这一点在 100U 小账户上尤其重要，因为一笔
「几乎用满现金」的买单，手续费是按 99.96U 而不是 100U 收的。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .account import Account


# --------------------------------------------------------------------------
# 交易场所参数
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class VenueSpec:
    """一个交易对的真实交易约束。字段名对齐 Binance exchangeInfo。"""

    symbol: str
    fee_rate_taker: float = 0.0004   # 4bp，与回测口径一致
    fee_rate_maker: float = 0.0002
    min_qty: float = 0.00001         # LOT_SIZE.minQty
    qty_step: float = 0.00001        # LOT_SIZE.stepSize
    min_notional: float = 5.0        # NOTIONAL.minNotional（USDT）
    tick_size: float = 0.01          # PRICE_FILTER.tickSize
    slippage_bps: float = 0.0        # 单边滑点，bps
    max_leverage: float = 1.0        # 现货 = 1，永续另设


# Binance BTCUSDT 现货。LOT_SIZE 实际为 0.00001，这里按任务书用 0.0001
# （更保守：强制更粗的粒度，等价于「最坏情况的最小下单量」）。
BINANCE_SPOT_BTCUSDT = VenueSpec(
    symbol="BTCUSDT",
    min_qty=0.0001,
    qty_step=0.0001,
    min_notional=5.0,
    tick_size=0.01,
)

# 对照用：零摩擦场地，只用来验证「框架本身不产生收益」，绝不能用于结论。
FRICTIONLESS = VenueSpec(
    symbol="TEST",
    fee_rate_taker=0.0,
    fee_rate_maker=0.0,
    min_qty=0.0,
    qty_step=1e-12,
    min_notional=0.0,
    tick_size=1e-8,
    slippage_bps=0.0,
)


# --------------------------------------------------------------------------
# 事件记录
# --------------------------------------------------------------------------

@dataclass
class Fill:
    ts: int
    symbol: str
    side: str
    qty: float
    price: float
    notional: float
    fee: float
    tag: str = ""            # 触发原因，便于归因（entry/exit/rebalance/force_close）

    def to_dict(self) -> dict:
        return {
            "ts": self.ts, "symbol": self.symbol, "side": self.side,
            "qty": round(self.qty, 10), "price": round(self.price, 8),
            "notional": round(self.notional, 8), "fee": round(self.fee, 8),
            "tag": self.tag,
        }


@dataclass
class Reject:
    ts: int
    symbol: str
    side: str
    requested_qty: float
    ref_price: float
    code: str
    reason: str
    allowed_qty: float = 0.0

    def to_dict(self) -> dict:
        return {
            "ts": self.ts, "symbol": self.symbol, "side": self.side,
            "requested_qty": round(self.requested_qty, 10),
            "allowed_qty": round(self.allowed_qty, 10),
            "ref_price": round(self.ref_price, 8),
            "code": self.code, "reason": self.reason,
        }


# 拒单代码常量，报告里按这个分类统计
R_BELOW_MIN_QTY = "BELOW_MIN_QTY"
R_BELOW_MIN_NOTIONAL = "BELOW_MIN_NOTIONAL"
R_INSUFFICIENT_CASH = "INSUFFICIENT_CASH"
R_INSUFFICIENT_POSITION = "INSUFFICIENT_POSITION"
R_SHORT_NOT_SUPPORTED = "SHORT_NOT_SUPPORTED"
R_INVALID_PRICE = "INVALID_PRICE"


# --------------------------------------------------------------------------
# 量化工具
# --------------------------------------------------------------------------

def quantize_down(value: float, step: float) -> float:
    """向下取整到 step 的整数倍。

    向下而不是就近：向上取整可能让数量超过可用现金/持仓，
    那是把「差一点点」变成「透支」。
    """
    if step <= 0:
        return value
    n = math.floor(value / step + 1e-9)
    return round(n * step, 12)


def quantize_price(price: float, tick: float) -> float:
    """按 tick 就近对齐（价格可以双向取整，方向由滑点决定）。"""
    if tick <= 0:
        return price
    n = math.floor(price / tick + 0.5)
    # 8 位小数足够覆盖 0.01 / 0.0001 等所有常见 tick，同时抹掉浮点噪声
    return round(n * tick, 8)


# --------------------------------------------------------------------------
# 撮合
# --------------------------------------------------------------------------

@dataclass
class Broker:
    """单标的（或多标的，靠 symbol 区分）的撮合器。

    状态只有统计计数，没有「成交记录」——记录由 Runner 统一保管，
    broker 只负责判定与回报。这样「谁记了什么」只有一处，不会对不上。
    """

    venue: VenueSpec = BINANCE_SPOT_BTCUSDT
    n_fills: int = 0
    n_rejects: int = 0
    reject_by_code: dict[str, int] = field(default_factory=dict)
    fees_total: float = 0.0

    # ---- 下单量计算（供 runner 做仓位 sizing，保证不会一上来就透支） ----

    def buy_qty_for_cash(self, cash: float, price: float,
                         weight: float = 1.0, *, quantize: bool = True) -> float:
        """给定现金与目标权重，能买多少（已含费、滑点）。

        `weight=1.0` 表示「尽可能用满现金」。分母用 `price*(1+slip)`，
        因为买单实际成交价会往上滑。

        `quantize=False` 返回**未对齐步长**的精确需求，交给 broker 自己去
        拒单。这一点很关键：如果这里先把 0.000027 抹成 0，broker 就会看到
        「差额为 0」而当作没下单，**拒单永远触发不了**——
        一个 2U 的仓位会被静默吞掉，而真实盘上它是一笔明确的拒单。
        """
        if price <= 0 or cash <= 0 or weight <= 0:
            return 0.0
        slip = self.venue.slippage_bps / 1e4
        eff_price = price * (1.0 + slip)
        budget = cash * weight
        # 留出手续费：(qty*eff)*(1+fee) <= budget
        qty = budget / (eff_price * (1.0 + self.venue.fee_rate_taker))
        return quantize_down(qty, self.venue.qty_step) if quantize else qty

    # ---- 主入口 ----

    def execute(self, account: Account, symbol: str, target_qty: float,
                ref_price: float, ts: int, tag: str = "") -> Fill | Reject | None:
        """把账户持仓调整到 `target_qty`。

        返回：
          * `Fill`    —— 成交
          * `Reject`  —— 被约束拒绝（已记录原因）
          * `None`    —— 差额小于一个步长，无需下单（不是拒单，是没单）
        """
        if ref_price is None or not (ref_price > 0) or math.isnan(ref_price):
            return self._reject(ts, symbol, "BUY", 0.0, ref_price or 0.0,
                                R_INVALID_PRICE,
                                f"参考价非法: {ref_price!r}")

        if target_qty < -1e-12:
            return self._reject(ts, symbol, "SELL", abs(target_qty), ref_price,
                                R_SHORT_NOT_SUPPORTED,
                                "现货口径不允许做空（target_qty < 0）")
        target_qty = max(0.0, target_qty)

        current = account.position(symbol).qty
        delta = target_qty - current
        step = self.venue.qty_step

        # 「差额不足一个步长」只有在**已有持仓**时才当噪声放过：
        # 那是调整现有仓位的舍入抖动，下单没有意义。
        # 但**空仓要建仓**时不能这么判——那是一个真实的下单请求，
        # 只是量太小下不出去，必须走拒单，让「想开仓但开不出来」留痕。
        if abs(delta) < step * 0.5 and current > 0:
            return None

        side = "BUY" if delta > 0 else "SELL"
        qty = quantize_down(abs(delta), step)
        if qty <= 0:
            return self._reject(ts, symbol, side, abs(delta), ref_price,
                                R_BELOW_MIN_QTY,
                                f"请求量 {abs(delta):.10f} 不足一手"
                                f"（步长 {step}，一手约 {step * ref_price:.4f} USDT）",
                                allowed_qty=step)

        if qty + 1e-12 < self.venue.min_qty:
            return self._reject(ts, symbol, side, qty, ref_price,
                                R_BELOW_MIN_QTY,
                                f"数量 {qty:.10f} < 最小下单量 {self.venue.min_qty}",
                                allowed_qty=self.venue.min_qty)

        # 先滑点，再对齐 tick（顺序反了会低估滑点）
        slip = self.venue.slippage_bps / 1e4
        raw_price = ref_price * (1.0 + slip) if side == "BUY" else ref_price * (1.0 - slip)
        price = quantize_price(raw_price, self.venue.tick_size)
        if price <= 0:
            return self._reject(ts, symbol, side, qty, ref_price,
                                R_INVALID_PRICE, f"滑点后价格非法: {price}")

        notional = qty * price
        if notional + 1e-12 < self.venue.min_notional:
            return self._reject(ts, symbol, side, qty, ref_price,
                                R_BELOW_MIN_NOTIONAL,
                                f"名义额 {notional:.6f} < 最小名义额 "
                                f"{self.venue.min_notional}",
                                allowed_qty=self.venue.min_notional / price)

        fee = notional * self.venue.fee_rate_taker

        if side == "BUY":
            if account.cash + 1e-9 < notional + fee:
                return self._reject(
                    ts, symbol, side, qty, ref_price, R_INSUFFICIENT_CASH,
                    f"需要 {notional + fee:.6f}，可用现金 {account.cash:.6f}",
                    allowed_qty=self.buy_qty_for_cash(account.cash, ref_price))
        else:
            if current + 1e-12 < qty:
                return self._reject(
                    ts, symbol, side, qty, ref_price, R_INSUFFICIENT_POSITION,
                    f"持仓 {current:.10f} < 卖出量 {qty:.10f}（现货不允许裸空）",
                    allowed_qty=current)

        account.apply_fill(symbol, side, qty, price, fee)
        self.n_fills += 1
        self.fees_total += fee
        return Fill(ts=ts, symbol=symbol, side=side, qty=qty, price=price,
                    notional=notional, fee=fee, tag=tag)

    # ---- 内部 ----

    def _reject(self, ts: int, symbol: str, side: str, requested: float,
                ref_price: float, code: str, reason: str,
                allowed_qty: float = 0.0) -> Reject:
        self.n_rejects += 1
        self.reject_by_code[code] = self.reject_by_code.get(code, 0) + 1
        return Reject(ts=ts, symbol=symbol, side=side,
                      requested_qty=requested, ref_price=ref_price,
                      code=code, reason=reason, allowed_qty=allowed_qty)
