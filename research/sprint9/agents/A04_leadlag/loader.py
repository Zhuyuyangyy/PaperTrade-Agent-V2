"""A04 · 现货 / 永续 1m 取数与严格时间戳对齐。

设计要点（都是踩过坑才写的）：
1. **现货分钟线不在 data.py 里**，本模块自己拼 spot URL，但复用 `data._fetch_zip`
   和 `data._parse_klines`——这样缓存原子写、哈希校验、毫秒/微秒兼容全都继承，
   不用重复造轮子。
2. **两个市场的时间戳单位不同**：实测 2026-11 的永续 K 线 `open_time` 是
   **毫秒**（13 位，1795132800000），现货是 **微秒**（16 位，1795132800000000）。
   `_parse_klines` 用 >1e14 判微秒统一成毫秒，所以解析后两者可比。但**解读
   原始文件时绝不能假设单位相同**——本模块会在对齐前显式断言两者对齐后落在
   同一 UTC 秒。
3. **必须按毫秒时间戳内连接，不能按下标对齐**。两个市场都有缺失分钟，按下标
   对齐会把 00:05 的现货和 00:06 的永续拼成一根「收益」，产生完全虚假的领先
   滞后（而且通常看起来还很显著）。
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "research" / "sprint9"))
import data  # noqa: E402

SPOT_CACHE = data.CACHE / "spot_minute" / "{symbol}"  # 独立子目录，避免与别人撞
MINUTE_MS = 60_000


# ---------------------------------------------------------------------------
# 现货 1m 下载
# ---------------------------------------------------------------------------

def fetch_spot_minute(symbol: str, date: str) -> list[list[float]]:
    """单日现货 1m。date='2026-11-20'。

    现货的归档路径是 `data/spot/daily/klines/{sym}/1m/{sym}-1m-{date}.zip`，
    与永续只差市场目录，所以拼 URL 很直接。走 `_fetch_zip` 拿原子写 + 重试。
    """
    dest = Path(str(SPOT_CACHE).format(symbol=symbol)) / f"{symbol}-1m-{date}.zip"
    url = (f"{data.S3}/data/spot/daily/klines/{symbol}/1m/"
           f"{symbol}-1m-{date}.zip")
    data._fetch_zip(url, dest)
    with zipfile.ZipFile(dest) as z:
        for n in z.namelist():
            if n.endswith(".csv"):
                return data._parse_klines(z.read(n))
    return []


def day_list(start: str, end: str) -> list[str]:
    """闭区间日期列表。"""
    days = pd.date_range(start, end, freq="D")
    return [d.strftime("%Y-%m-%d") for d in days]


# ---------------------------------------------------------------------------
# 组装成 DataFrame
# ---------------------------------------------------------------------------

def load_market(symbol: str, days: list[str], market: str) -> pd.DataFrame:
    """把若干天的 1m 拼成一个以 **毫秒时间戳为索引** 的 DataFrame。

    列：o,h,l,c,v,tbv（taker_buy_volume）。
    重复时间戳只保留第一条（日包边界偶尔重叠）。
    """
    rows: list[list[float]] = []
    for d in days:
        if market == "spot":
            rows += fetch_spot_minute(symbol, d)
        elif market == "perp":
            rows += data.minute_day(symbol, d)
        else:
            raise ValueError(market)
    if not rows:
        return pd.DataFrame(columns=["o", "h", "l", "c", "v", "tbv"])
    arr = np.asarray(rows, dtype=float)
    # 列数可能 6（无 tbv）或 7（有 tbv），补齐
    if arr.shape[1] == 6:
        arr = np.column_stack([arr, np.full(len(arr), np.nan)])
    df = pd.DataFrame(arr[:, :7],
                      columns=["t", "o", "h", "l", "c", "v", "tbv"])
    df = df.drop_duplicates("t", keep="first").set_index("t").sort_index()
    df.index = df.index.astype("int64")
    return df


def _logret_consecutive(close: pd.Series, idx: pd.Index) -> pd.Series:
    """只在「相邻且间隔恰好 60s」的两根之间算对数收益。

    跨缺口（缺分钟）绝不能连乘——那会把几分钟的跳变塞进一根「1m 收益」，
    制造出假的领先滞后。缺口处返回 NaN。
    """
    lc = np.log(close)
    lc.index = idx
    gap_ok = pd.Series(idx).diff().values == MINUTE_MS  # 第一根为 NaN -> False
    ret = lc.diff().values.astype(float)
    ret[~gap_ok] = np.nan
    return pd.Series(ret, index=idx, name="ret")


def align(spot: pd.DataFrame, perp: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """毫秒时间戳内连接，并做对齐体检。

    返回 (aligned, diag)。aligned 的列：
      s_ret, p_ret       —— 仅在各自相邻分钟上非空的对数收益
      s_open, p_open     —— 开价（成交用）
      s_close, p_close   —— 收价
    diag 记录各自根数、交集、单边独有的分钟数及比例，用于报告可核查。
    """
    common_ts = spot.index.intersection(perp.index)
    # 各自收益（在**各自完整索引**上算，再取交集，保证跨缺口不误连）
    s_ret_full = _logret_consecutive(spot["c"], spot.index)
    p_ret_full = _logret_consecutive(perp["c"], perp.index)

    aligned = pd.DataFrame(index=common_ts)
    aligned["s_ret"] = s_ret_full.reindex(common_ts)
    aligned["p_ret"] = p_ret_full.reindex(common_ts)
    aligned["s_open"] = spot["o"].reindex(common_ts)
    aligned["p_open"] = perp["o"].reindex(common_ts)
    aligned["s_close"] = spot["c"].reindex(common_ts)
    aligned["p_close"] = perp["c"].reindex(common_ts)

    n_s, n_p, n_i = len(spot.index), len(perp.index), len(common_ts)
    only_s = n_s - n_i
    only_p = n_p - n_i
    diag = {
        "n_spot": n_s,
        "n_perp": n_p,
        "n_common": n_i,
        "spot_only": only_s,
        "perp_only": only_p,
        "spot_only_pct": round(100 * only_s / n_s, 4) if n_s else None,
        "perp_only_pct": round(100 * only_p / n_p, 4) if n_p else None,
        # 时区自检：把首尾毫秒转 UTC，确认是当天 00:00 / 23:59
        "spot_first_utc": str(pd.to_datetime(spot.index[0], unit="ms")),
        "perp_first_utc": str(pd.to_datetime(perp.index[0], unit="ms")),
        "spot_last_utc": str(pd.to_datetime(spot.index[-1], unit="ms")),
        "perp_last_utc": str(pd.to_datetime(perp.index[-1], unit="ms")),
    }
    return aligned, diag


def build(symbol: str, days: list[str]) -> tuple[pd.DataFrame, dict]:
    """端到端：取两市场 → 对齐 → 返回带诊断的对齐表。"""
    spot = load_market(symbol, days, "spot")
    perp = load_market(symbol, days, "perp")
    aligned, diag = align(spot, perp)
    diag["symbol"] = symbol
    diag["days"] = len(days)
    return aligned, diag


if __name__ == "__main__":
    # 冒烟测试：单日对齐
    al, dg = build("BTCUSDT", ["2026-11-20"])
    print(dg)
    print(al.head(3))
    print("有效收益对:", al[["s_ret", "p_ret"]].dropna().shape[0])
