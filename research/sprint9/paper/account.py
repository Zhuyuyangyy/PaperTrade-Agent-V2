"""账户：100U 初始金，现金 / 持仓 / 保证金 / 权益。

## 一条硬规则：不追加、不重置

模拟盘最常见的作弊方式不是改策略，是**在亏钱之后重开一个干净的账户**，
或者「先补点钱让仓位能开出来」。这两种操作都会让最终收益数字失去意义：
一个曾经亏到 60U 又被打回 100U 的策略，看起来和从没亏过一模一样。

所以这里的 `initial_cash` 只能构造时给一次，`reset()` 无论传什么参数都
**直接抛 AssertionError**，并且 `reset_attempts` 计数会留在快照里——
如果真的有人调了，事后审计能看到调用痕迹，而不是被静默忽略。

`deposit()` / `withdraw()` 干脆不提供。没有这个 API，就没有误用的可能。

## 保证金

本框架只做现货口径（`qty >= 0`，不卖空）。裸空在 100U 账户上是保证金交易，
爆仓价格与维持保证金率会引入一整套新的建模假设；本轮没有任何策略接近需要
做空的程度，加了就是给未来埋雷。如果以后要开永续，`margin_used` 字段
已经预留，但当前恒为 0，且**空头方向会被 broker 直接拒绝**。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 初始本金，写死。改动这个数字等于换了一个实验，必须重跑全部对照。
INITIAL_CASH = 100.0


@dataclass
class Position:
    """单一标的的持仓。只支持多头（现货口径）。"""

    symbol: str
    qty: float = 0.0          # 持仓数量
    avg_price: float = 0.0    # 加权平均开仓价
    realized_pnl: float = 0.0  # 该标的历史已实现盈亏（含费）

    @property
    def is_flat(self) -> bool:
        return abs(self.qty) < 1e-12

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "qty": round(self.qty, 10),
            "avg_price": round(self.avg_price, 8),
            "realized_pnl": round(self.realized_pnl, 8),
        }


@dataclass
class Account:
    """账户状态。

    所有变动都走 `apply_fill` / `apply_funding` 两个入口，别处不许直接改
    `cash`。这样「钱是怎么变少的」永远能对上账。
    """

    initial_cash: float = INITIAL_CASH
    cash: float = field(default=INITIAL_CASH)
    positions: dict[str, Position] = field(default_factory=dict)
    margin_used: float = 0.0
    fees_paid: float = 0.0
    funding_paid: float = 0.0      # 正数=付出，负数=收到
    reset_attempts: int = 0        # 有人调 reset 就 +1，留痕
    _frozen: bool = True           # 构造后 initial_cash 不可改

    # ---------------- 不变式 ----------------

    def __post_init__(self) -> None:
        assert self.initial_cash == INITIAL_CASH, (
            f"初始本金必须为 {INITIAL_CASH}U，收到 {self.initial_cash}。"
            " 改本金等于换实验，不允许。"
        )
        self.cash = float(self.initial_cash)

    def reset(self, *args, **kwargs):  # noqa: ANN002, ANN003
        """永远拒绝。留在 API 里是为了让误用立刻炸掉，而不是静默成功。"""
        self.reset_attempts += 1
        raise AssertionError(
            "账户不允许重置。亏损就是亏损；要跑新实验请新建 Account 实例，"
            "并在报告里说明这是第几个账户。"
        )

    def deposit(self, amount: float):  # noqa: ARG002
        raise AssertionError(
            "账户不允许追加资金。100U 就是 100U——"
            "能靠追加本金跑通的策略，在真实小账户上跑不通。"
        )

    withdraw = deposit

    # ---------------- 状态变更 ----------------

    def position(self, symbol: str) -> Position:
        if symbol not in self.positions:
            self.positions[symbol] = Position(symbol=symbol)
        return self.positions[symbol]

    def apply_fill(self, symbol: str, side: str, qty: float,
                   price: float, fee: float) -> float:
        """记一笔成交。返回本笔已实现盈亏（仅卖出时有意义）。

        买入：现金减少 `qty*price + fee`，均价按成交额加权。
        卖出：现金增加 `qty*price - fee`，均价不变（剩余持仓成本不变），
              已实现盈亏 = (price - avg_price)*qty - fee。
        """
        pos = self.position(symbol)
        notional = qty * price
        assert qty > 0, f"成交数量必须为正，收到 {qty}"
        assert price > 0, f"成交价必须为正，收到 {price}"

        if side == "BUY":
            assert self.cash + 1e-9 >= notional + fee, (
                f"现金不足：需要 {notional + fee:.8f}，只有 {self.cash:.8f}。"
                " broker 应该在更早的地方拒单，走到这里说明有透支漏洞。"
            )
            new_qty = pos.qty + qty
            pos.avg_price = ((pos.avg_price * pos.qty) + notional) / new_qty
            pos.qty = new_qty
            self.cash -= notional + fee
            self.fees_paid += fee
            return 0.0

        if side == "SELL":
            assert pos.qty + 1e-12 >= qty, (
                f"持仓不足：有 {pos.qty}，要卖 {qty}。现货不允许裸空。"
            )
            realized = (price - pos.avg_price) * qty - fee
            pos.qty -= qty
            pos.realized_pnl += realized
            self.cash += notional - fee
            self.fees_paid += fee
            if pos.is_flat:
                pos.qty = 0.0
                pos.avg_price = 0.0
            return realized

        raise ValueError(f"未知方向 {side!r}，只接受 BUY / SELL")

    def apply_funding(self, amount: float) -> None:
        """资金费。正数=付出。只影响现金，不改持仓。"""
        self.cash -= amount
        self.funding_paid += amount

    # ---------------- 估值 ----------------

    def market_value(self, prices: dict[str, float]) -> float:
        mv = 0.0
        for sym, pos in self.positions.items():
            if pos.is_flat:
                continue
            px = prices.get(sym)
            assert px is not None, f"缺 {sym} 的估值价，不能用 0 或历史价代替"
            mv += pos.qty * px
        return mv

    def equity(self, prices: dict[str, float]) -> float:
        """权益 = 现金 + 持仓市值。现货口径下没有负债项。"""
        return self.cash + self.market_value(prices)

    def gross_exposure(self, prices: dict[str, float]) -> float:
        """总敞口（持仓市值绝对值之和）。"""
        return abs(self.market_value(prices))

    def exposure_ratio(self, prices: dict[str, float]) -> float:
        eq = self.equity(prices)
        if eq <= 0:
            return 0.0
        return self.gross_exposure(prices) / eq

    # ---------------- 快照 ----------------

    def snapshot(self, prices: dict[str, float]) -> dict:
        eq = self.equity(prices)
        return {
            "cash": round(self.cash, 8),
            "market_value": round(self.market_value(prices), 8),
            "equity": round(eq, 8),
            "exposure_ratio": round(self.exposure_ratio(prices), 6),
            "margin_used": round(self.margin_used, 8),
            "fees_paid": round(self.fees_paid, 8),
            "funding_paid": round(self.funding_paid, 8),
            "total_return_pct": round((eq / self.initial_cash - 1.0) * 100.0, 6),
            "positions": [p.to_dict() for p in self.positions.values()
                          if not p.is_flat],
            "reset_attempts": self.reset_attempts,
        }
