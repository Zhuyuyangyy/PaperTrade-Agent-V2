"""面板构建：把多个币的日线对齐成**平衡面板**。

## 为什么要平衡

M3（PCA）必须在某一天拿到**全部 N 个币的同一窗口收益**才能做特征分解。
如果面板是「能用就用」，那么每一天参与 PCA 的币集合都不一样，
主成分的载荷在不同天之间就不可比 —— 而我们要比较的恰恰是
「三种因子模型谁剥得更干净」，载荷不可比会让这个比较失去意义。

所以主实验用**严格平衡面板**：日期取所有币的交集，缺一天就整段截掉。

## 代价（必须写在报告里）

本地 15 个币里 EOSUSDT 在 2025-05-26 之后没有数据（退市/停止更新）。
取严格交集会把面板截到 2025-05-26，损失最近 18 个月。

两条路各有代价：

| 选择 | 代价 |
|---|---|
| 保留 EOS（15 币，到 2025-05） | 损失最近 18 个月 |
| 剔除 EOS（14 币，到 2026-11） | **幸存者偏差**（本地唯一的退市币被删掉） |

做法：**主结果用 15 币（无幸存者偏差），稳健性检查用 14 币（覆盖到最新）**。
两者结论一致才敢下判断；不一致就如实说明是哪个方向不稳。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[4]
DATA_DIR = ROOT / "research" / "tsmom" / "data"

ALL_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT",
    "DOGEUSDT", "LTCUSDT", "LINKUSDT", "TRXUSDT", "ETCUSDT", "XLMUSDT",
    "BCHUSDT", "DOTUSDT", "EOSUSDT",
]


def read_ohlcv(symbol: str) -> list[dict]:
    """读一个币的日线，保持 CSV 原始顺序（已按时间升序）。"""
    p = DATA_DIR / f"{symbol}.csv"
    if not p.is_file():
        raise FileNotFoundError(p)
    out = []
    with p.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            out.append({"t": int(row["t"]),
                        "o": float(row["o"]), "h": float(row["h"]),
                        "l": float(row["l"]), "c": float(row["c"]),
                        "v": float(row["v"])})
    out.sort(key=lambda c: c["t"])
    return out


@dataclass
class Panel:
    """平衡面板。

    `candles[sym]` 与 `dates` 一一对应，长度相同。
    `closes` / `rets` 是 T×N 矩阵，行=日期，列=symbol 顺序。
    `rets[0]` 恒为 nan（没有前一天）。
    """
    symbols: list[str]
    dates: list[int]
    candles: dict[str, list[dict]]

    @property
    def n_days(self) -> int:
        return len(self.dates)

    @property
    def n_syms(self) -> int:
        return len(self.symbols)

    @cached_property
    def closes(self) -> np.ndarray:
        return np.column_stack(
            [[c["c"] for c in self.candles[s]] for s in self.symbols])

    @cached_property
    def rets(self) -> np.ndarray:
        c = self.closes
        r = np.full_like(c, np.nan)
        r[1:] = c[1:] / c[:-1] - 1.0
        return r

    def date_str(self, i: int) -> str:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(self.dates[i] / 1000,
                                          _dt.UTC).strftime("%Y-%m-%d")

    def summary(self) -> dict:
        return {"symbols": self.symbols, "n_days": self.n_days,
                "start": self.date_str(0), "end": self.date_str(-1)}


def build_panel(symbols: list[str] | None = None,
                start: str | None = None,
                end: str | None = None) -> Panel:
    """构造严格平衡面板。

    start/end 是 'YYYY-MM-DD' 字符串（含端点），在取交集**之后**再截，
    这样「某币某段缺失」不会被 start/end 掩盖。
    """
    symbols = list(symbols or ALL_SYMBOLS)
    raw = {s: read_ohlcv(s) for s in symbols}

    common: set[int] | None = None
    for s in symbols:
        ds = {c["t"] for c in raw[s]}
        common = ds if common is None else (common & ds)
    assert common is not None
    dates = sorted(common)

    if start or end:
        def _ms(d: str) -> int:
            import datetime as _dt
            y, m, dd = map(int, d.split("-"))
            return int(_dt.datetime(y, m, dd, tzinfo=_dt.UTC).timestamp() * 1000)
        lo = _ms(start) if start else -10**18
        hi = _ms(end) if end else 10**18
        dates = [d for d in dates if lo <= d <= hi]

    if len(dates) < 300:
        raise ValueError(f"面板只剩 {len(dates)} 天，无法做 250 天滚动估计")

    kept = set(dates)
    candles = {s: [c for c in raw[s] if c["t"] in kept] for s in symbols}
    for s in symbols:
        assert len(candles[s]) == len(dates), f"{s} 长度不齐"

    return Panel(symbols=symbols, dates=dates, candles=candles)


def load_primary() -> Panel:
    """主面板：15 币，无幸存者偏差，到 EOS 退市为止。"""
    return build_panel(ALL_SYMBOLS, start="2020-08-18")


def load_robust() -> Panel:
    """稳健性面板：剔除 EOS，覆盖到 2026-11。"""
    syms = [s for s in ALL_SYMBOLS if s != "EOSUSDT"]
    return build_panel(syms, start="2020-08-18")
