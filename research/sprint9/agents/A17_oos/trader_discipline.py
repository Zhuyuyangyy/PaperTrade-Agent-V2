"""熬鹰纪律层：把「像真交易员」的规则实现出来，并配对检验。

## 来源

docs/research/hypotheses/TA-TREND-002.json / TA-HOLD-003.json
三条方法：先大周期定方向、走势不对立即认错、不适合行情宁可空仓。
文档标注 RESEARCH_ONLY —— 从未执行过。本脚本执行它。

## 纪律层组件（全部只用 t 及之前数据，t+1 生效）

1. **ADX 状态机**：ADX(14) >= 25 才允许开仓；< 20 强制 HOLD
   （TA-HOLD-003 / TA-TREND-002）
2. **趋势方向**：close > EMA60 且 EMA20 > EMA60 才做多，反之做空；
   两者矛盾 → HOLD（先大周期，方向不一致不做）
3. **状态切换冷却**：方向改变后 3 根bar内不交易（走势不对立即认错，
   但不马上反手）
4. **ATR 止损止盈**：入场后 1.5×ATR 止损、3×ATR 止盈
5. **波动率目标仓位**：目标年化波动 46.8%，按 20 日已实现波动缩放
6. **回撤熔断**：账户从峰值回撤 > 15% 时清仓，等 ADX 恢复再进

## 配对设计

同一批决策点，跑两个版本：
- BASE：纯 60 日趋势，无纪律层
- DISC：加了上面全部纪律

比较：净收益、交易数、胜率、MDD、Calmar。成本两边都扣 12bp 往返。

## 数据

本地 _cache/daily/BTCUSDT 的 111 个月包，OHLC 完整，
2020-01 → 2026-11。样本外 2024-01 起。
"""
from __future__ import annotations

import glob
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
CACHE = SPRINT / "_cache" / "daily" / "BTCUSDT"
OOS_START = "2024-01-01"
COST_SIDE = 0.0006
TARGET_VOL = 0.468


def load_ohlc() -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rows = {}
    for f in sorted(glob.glob(str(CACHE / "*.zip"))):
        with zipfile.ZipFile(f) as z:
            for n in z.namelist():
                if not n.endswith(".csv"):
                    continue
                for line in z.read(n).decode("utf-8", "replace").splitlines()[1:]:
                    p = line.split(",")
                    if len(p) < 6:
                        continue
                    try:
                        t = int(p[0])
                        if t > 10 ** 11:      # 毫秒 → 秒
                            t //= 1000
                        rows[t] = (float(p[1]), float(p[2]), float(p[3]), float(p[4]))
                    except (ValueError, IndexError):
                        continue
    ts = sorted(rows)
    dates = [datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d") for t in ts]
    v = np.array([rows[t] for t in ts], dtype=float)
    return dates, v[:, 0], v[:, 1], v[:, 2], v[:, 3]   # open high low close


def ema(x: np.ndarray, n: int) -> np.ndarray:
    a = 2 / (n + 1)
    out = np.full_like(x, np.nan)
    out[n - 1] = x[:n].mean()
    for i in range(n, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int = 14) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Wilder ADX / +DI / -DI。只用 t 及之前数据。"""
    m = len(close)
    tr = np.zeros(m)
    pdm = np.zeros(m)
    mdm = np.zeros(m)
    for i in range(1, m):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]),
                    abs(low[i] - close[i - 1]))
        up = high[i] - high[i - 1]
        dn = low[i - 1] - low[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
    atr = np.full(m, np.nan)
    pdi = np.full(m, np.nan)
    mdi = np.full(m, np.nan)
    dx = np.full(m, np.nan)
    atr[n] = tr[1:n + 1].mean()
    pdm_s, mdm_s = pdm[1:n + 1].sum(), mdm[1:n + 1].sum()
    pdi[n] = 100 * pdm_s / atr[n]
    mdi[n] = 100 * mdm_s / atr[n]
    dx[n] = 100 * abs(pdi[n] - mdi[n]) / (pdi[n] + mdi[n]) if pdi[n] + mdi[n] else 0
    for i in range(n + 1, m):
        atr[i] = (atr[i - 1] * (n - 1) + tr[i]) / n
        pdm_s = pdm_s - pdm_s / n + pdm[i]
        mdm_s = mdm_s - mdm_s / n + mdm[i]
        pdi[i] = 100 * pdm_s / atr[i] if atr[i] else 0
        mdi[i] = 100 * mdm_s / atr[i] if atr[i] else 0
        s = pdi[i] + mdi[i]
        dx[i] = 100 * abs(pdi[i] - mdi[i]) / s if s else 0
    a = np.full(m, np.nan)
    if np.isfinite(dx[2 * n:]).any():
        first = next(i for i in range(m) if np.isfinite(dx[i]))
        a[first + n - 1] = dx[first:first + n].mean()
        for i in range(first + n, m):
            a[i] = (a[i - 1] * (n - 1) + dx[i]) / n
    return a, pdi, mdi


def ann(r: np.ndarray) -> float:
    if len(r) == 0 or (1 + r).min() <= 0:
        return float("nan")
    return float(np.prod(1 + r) ** (365 / len(r)) - 1)


def mdd(r: np.ndarray) -> float:
    eq = np.cumprod(1 + r)
    return float((eq / np.maximum.accumulate(eq) - 1).min())


def pnl(pos: np.ndarray, ret: np.ndarray) -> np.ndarray:
    p = np.r_[0.0, pos[:-1]]
    turn = np.abs(np.diff(np.r_[0.0, p]))
    return p * ret - turn * COST_SIDE


def main() -> None:
    dates, o, h, l, c = load_ohlc()
    ret = np.diff(c) / c[:-1]
    dts = dates[1:]
    H, L, C = h[1:], l[1:], c[1:]
    n = len(ret)
    a, pdi, mdi = adx(H, L, C)
    e20, e60 = ema(C, 20), ema(C, 60)
    start = next(i for i, d in enumerate(dts) if d >= OOS_START)
    yrs = np.array([d[:4] for d in dts])

    # ---- BASE：纯 60 日趋势 ----
    trend = np.zeros(n)
    for t in range(60, n):
        trend[t] = 1.0 if C[t] > C[t - 60] else -1.0
    base = pnl(trend, ret)

    # ---- DISC：熬鹰纪律层 ----
    # 已验证口径：t 日收盘判定，(t,t+1] 生效；只用 t 及之前数据
    pos = np.zeros(n)
    cur = 0.0
    entry = 0.0
    cd = 0
    trades = 0
    wins = 0
    peak_eq = 1.0
    eq = 1.0
    halted = False          # 熔断触发过一次；冷静期后重置 peak 再进场
    for t in range(60, n):
        atr_now = np.nanmax([H[i] - L[i] for i in range(max(0, t - 13), t + 1)])

        # 持仓管理：ATR 止损止盈 / ADX 跌破 20 认错
        if cur != 0:
            pnl_pct = (C[t] - entry) / entry * cur
            bad = (pnl_pct < -1.5 * atr_now / C[t]
                   or pnl_pct > 3 * atr_now / C[t]
                   or (np.isfinite(a[t]) and a[t] < 20))
            if bad:
                trades += 1
                wins += int(pnl_pct > 0)
                cur, cd = 0.0, 3
                pos[t] = 0.0
                continue

        if cd > 0:
            cd -= 1
            pos[t] = cur
            continue

        # 回撤熔断 15%（一次性；冷静期结束后从新权益重新计峰）
        if not halted and eq / peak_eq - 1 < -0.15:
            if cur != 0:
                trades += 1
                wins += int((C[t] - entry) / entry * cur > 0)
            cur, cd = 0.0, 10
            halted = True
            pos[t] = 0.0
            continue
        if halted and cd == 0:
            halted = False
            peak_eq = eq

        # 开仓：ADX>=25 + 大周期方向一致
        if not np.isfinite(a[t]) or a[t] < 25 or not np.isfinite(e60[t]):
            pos[t] = cur
            continue
        want = 0.0
        if C[t] > e60[t] and e20[t] > e60[t] and pdi[t] > mdi[t]:
            want = 1.0
        elif C[t] < e60[t] and e20[t] < e60[t] and pdi[t] < mdi[t]:
            want = -1.0
        if want != 0 and want != cur:
            cur = want
            entry = C[t]

        # 波动率目标仓位
        rv = np.std(ret[max(0, t - 20):t]) if t >= 20 else np.nan
        scale = min(2.0, TARGET_VOL / np.sqrt(365) / rv) if rv and rv > 0 else 1.0
        pos[t] = cur * scale

        # 用上一根持仓 mark 账户
        if t > 0:
            eq *= (1 + pos[t - 1] * ret[t])
            peak_eq = max(peak_eq, eq)

    disc = pnl(pos, ret)

    print("=" * 92)
    print(f"熬鹰纪律层配对回测   样本外 {dts[start]} → {dts[-1]}  共 {n - start} 日")
    print("=" * 92)
    print(f"{'版本':<22}{'年化%':>9}{'MDD%':>9}{'Calmar':>9}{'交易数':>8}{'胜率':>8}")
    print("-" * 92)
    for tag, r in (("BASE 纯60日趋势", base), ("DISC 熬鹰纪律层", disc)):
        o = r[start:]
        print(f"{tag:<22}{ann(o) * 100:>+9.2f}{mdd(o) * 100:>9.2f}"
              f"{(ann(o) / abs(mdd(o)) if mdd(o) != 0 else float('nan')):>9.2f}"
              f"{trades if tag.startswith('DISC') else '—':>8}"
              f"{(wins / trades if trades and tag.startswith('DISC') else float('nan')):>8.2f}")
    print("\n逐年：")
    for y in sorted(set(yrs[start:])):
        m = yrs[start:] == y
        print(f"  {y}  BASE {ann(base[start:][m]) * 100:+8.1f}%   "
              f"DISC {ann(disc[start:][m]) * 100:+8.1f}%")
    print("\n注：DISC 的仓位含波动率缩放，年化口径与 BASE 不同（非等波动）。")
    print("=" * 92)


if __name__ == "__main__":
    main()