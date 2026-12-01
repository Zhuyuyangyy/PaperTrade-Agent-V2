"""策略接口与三个对照策略。

## 接口

一个策略只需实现一个方法：

    def on_bar(self, i: int, bars: Sequence[Bar]) -> float | None

* `i`      —— 当前 bar 序号
* `bars`   —— **只到 i 为止**的切片（`bars[:i+1]`），长度恒为 `i+1`
* 返回值   —— 目标暴露权重，`0.0` 空仓，`1.0` 满仓
* 返回 `None` 表示「这一根不改目标」，runner 不会下单也不会再平衡

三条不可违反的约定：

1. **看不到未来。** runner 传进来的就是 `bars[:i+1]`，不是整个序列。
   `len(bars) == i+1` 在 runner 里是硬断言，策略哪怕想偷看也没窗口。
2. **不算钱。** 手续费、滑点、最小下单量全在 broker 里，策略只表达方向
   和权重。自己算成本的策略会悄悄把成本算两遍或算漏。
3. **不改账户。** `on_bar` 是纯查询，任何写账户的操作都在 runner 里。

第 3 条不是洁癖：一旦策略能直接动账户，`always_flat == 100.00` 这条
自检就失去意义了，因为失败可能来自策略而不是框架。

## 三个对照策略

它们都不该赚钱，用途是把框架的「零收益基线」钉住：

* `AlwaysFlat`  —— 全程空仓。终值必须**恰好** 100.00。差一分钱就是框架漏财。
* `AlwaysLong`  —— 首根收盘全额买入，末根收盘卖出。收益可用手算复核：
  终值 = `100 * (1-4bp) * (P_end/P_start) * (1-4bp)`，再扣掉 LOT_SIZE 取整损失。
* `RandomEntry` —— 固定种子随机进出。种子固定意味着可复现；期望上应该
  接近 0 减去换手成本。**如果它稳定赚钱，说明框架在编造成交。**
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Callable, Protocol, Sequence


@dataclass(frozen=True)
class Bar:
    """一根 K 线。字段名对齐 Binance klines。"""

    t: int
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0

    def to_dict(self) -> dict:
        return {"t": self.t, "o": self.o, "h": self.h,
                "l": self.l, "c": self.c, "v": self.v}

    def price_ok(self) -> bool:
        """价格自洽性：全为正、高>=低、收在 [低,高] 之间。

        不做「修正」（比如把 c 夹到 [l,h]）——修了就看不出数据坏了。
        """
        if not all(isinstance(x, float) or isinstance(x, int)
                   for x in (self.o, self.h, self.l, self.c)):
            return False
        if min(self.o, self.h, self.l, self.c) <= 0:
            return False
        if self.h < self.l:
            return False
        eps = 1e-9
        return (self.l - eps <= self.c <= self.h + eps
                and self.l - eps <= self.o <= self.h + eps)


class Strategy(Protocol):
    """策略协议。`name` 用于报告，`on_bar` 是唯一入口。"""

    name: str

    def on_bar(self, i: int, bars: Sequence[Bar]) -> float | None: ...


# --------------------------------------------------------------------------
# 对照策略
# --------------------------------------------------------------------------

@dataclass
class AlwaysFlat:
    """全程空仓。这是框架的零基线。

    它一笔都不交易、一分钱都不动。终值不是 100.00 就说明框架有问题：
    要么凭空记账，要么把没成交的单子当成了成交。
    """

    name: str = "always_flat"

    def on_bar(self, i: int, bars: Sequence[Bar]) -> float | None:
        return 0.0


@dataclass
class AlwaysLong:
    """首根收盘满仓买入，之后不动，末根收盘卖出。

    不设再平衡：中途波动不改变持仓数量。所以它的收益结构完全由
    「首尾两个价格 + 两次 4bp + 一次 LOT_SIZE 取整」决定，可以手算复核。

    这正是它作为对照的价值——**唯一一个能被独立验算的策略**。
    """

    name: str = "always_long"
    _entered: bool = False

    def on_bar(self, i: int, bars: Sequence[Bar]) -> float | None:
        if i == 0:
            self._entered = True
            return 1.0
        return None            # 持有，不再平衡


@dataclass
class RandomEntry:
    """固定种子随机进出。

    用来检验「框架不会凭空产生收益」：随机方向在扣除换手成本后，
    期望必须 <= 0。如果它稳定为正，最可能的解释是成交价用了当根收盘
    之后的信息，或者手续费没扣。

    种子写死在构造时，同一份数据、同一个种子，结果必须逐位一致。
    """

    seed: int = 20261130
    p_enter: float = 0.08
    p_exit: float = 0.25
    name: str = "random_entry"
    _rng: random.Random = None  # type: ignore[assignment]
    _in: bool = False

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    def on_bar(self, i: int, bars: Sequence[Bar]) -> float | None:
        if i == 0:
            return 0.0                  # 第一根不动，避免和 always_long 混淆
        if not self._in:
            if self._rng.random() < self.p_enter:
                self._in = True
                return 1.0
            return None
        if self._rng.random() < self.p_exit:
            self._in = False
            return 0.0
        return None


# --------------------------------------------------------------------------
# 适配器
# --------------------------------------------------------------------------

@dataclass
class CallableStrategy:
    """把一个 `(i, closes) -> weight` 的函数包成策略。

    给未来接真实策略用：研究侧的信号函数通常只吃 `closes`，
    这里把 `bars[:i+1]` 的收盘价切出来喂进去，天然不可能前视。
    """

    name: str
    fn: Callable[[int, Sequence[float]], float | None]

    def on_bar(self, i: int, bars: Sequence[Bar]) -> float | None:
        closes = [b.c for b in bars]
        return self.fn(i, closes)
