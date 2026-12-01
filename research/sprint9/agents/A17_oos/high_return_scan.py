"""高收益方向扫描：三个未被测过的结构，统一严格口径。

## 为什么这次不设「跑赢 T-bill」目标

用户明确：纯模拟盘、找高收益、不碰真钱。所以这次只问
「有没有哪个结构能打出年化 30%+ 且样本外稳健」，不做保守筛。

## 三个方向

1. **MTF 共振**：20/60/250 日趋势同向才满仓，分歧时空仓。
   假设：过滤震荡期能提高胜率与收益。
2. **波动率状态**：用 rng（日内振幅）分位条件。低波加仓、高波减仓；
   以及波动率突破（今日 rng > 过去 20 日 2σ）追击。
3. **截面极值集中**：全池 508 币动量排序，只取最极端多空各 N 个
   （N=5/10/20），而非 A17 的 234 腿等权。假设：集中持仓放大收益。

## 统一口径（防口径漂移）

- 信号 t 日收盘算，收益记 (t, t+1]
- 成本 12bp 往返（截面按换手计）
- 样本外 2024-01-01 → 2026-10-31
- 逐年拆解 + 21 日块自助 CI
- 对照：买入持有 BTC、T-bill 4%

## 判定

高收益候选需同时满足：
- 样本外年化 > 30%
- 块自助 CI 下界 > 0
- 至少 2 个不同年份为正（防单一年份撑起）
- **t-1 日信号版本仍为正**（防同期对齐伪影）

前三条通过后仍须做「信号延后一天」与「全期存续标的」两项复验。
本脚本扫描出的两个高分配置（截面 Top5 +71.3%、波动率状态 +36.3%）
均在前两条复验中归零，详见 A17_oos.md 附 I。
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

PANEL = Path(__file__).resolve().parents[2] / "_tmp" / "panel.npz"
OOS_START = "2024-01-01"
COST_RT = 0.0012          # 往返 12bp
COST_SIDE = 0.0006        # 单边 6bp
HIGH_BAR = 0.30           # 高收益门槛年化 30%


def load() -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    return dates, syms, d["close"].astype(float), d["qv"].astype(float), d["rng"].astype(float)


def ann(r: np.ndarray) -> float:
    if len(r) == 0 or (1 + r).min() <= 0:
        return float("nan")
    return float(np.prod(1 + r) ** (365 / len(r)) - 1)


def mdd(r: np.ndarray) -> float:
    eq = np.cumprod(1 + r)
    return float((eq / np.maximum.accumulate(eq) - 1).min())


def block_ci(r: np.ndarray, n_boot: int = 1500, block: int = 21,
             seed: int = 7) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    n = len(r)
    means = []
    for _ in range(n_boot):
        idx = np.concatenate([
            (rng.integers(0, n, 1) + np.arange(block)) % n
            for _ in range(int(np.ceil(n / block)))
        ])[:n]
        means.append(r[idx].mean())
    lo, hi = np.percentile(means, [2.5, 97.5])
    return lo * 365, hi * 365


def to_oos(dates: list[str], arr: np.ndarray) -> tuple[np.ndarray, list[str]]:
    m = np.array([d >= OOS_START for d in dates])
    return arr[m], [d for d, k in zip(dates, m) if k]


def pnl_from_pos(pos: np.ndarray, ret: np.ndarray, side_cost: float) -> np.ndarray:
    pos = np.r_[0.0, pos[:-1]]           # t 信号 → t+1 持仓
    turn = np.abs(np.diff(np.r_[0.0, pos]))
    return pos * ret - turn * side_cost


def report(tag: str, r: np.ndarray, yrs: np.ndarray) -> dict:
    a = ann(r)
    lo, hi = block_ci(r)
    dd = mdd(r)
    yearly = {y: ann(r[yrs == y]) for y in sorted(set(yrs))}
    npos = sum(1 for v in yearly.values() if v > 0)
    ok = (a > HIGH_BAR) and (lo > 0) and (npos >= 2)
    print(f"  {tag:<28} 年化 {a * 100:>+8.2f}%  MDD {dd * 100:>7.2f}%  "
          f"CI[{lo * 100:>+7.1f},{hi * 100:>+7.1f}]  "
          f"正年 {npos}/{len(yearly)}  {'★候选' if ok else ''}")
    return {"tag": tag, "ann": a, "mdd": dd, "ci_lo": lo, "ci_hi": hi,
            "yearly": yearly, "npos": npos, "pass": ok}


def main() -> None:
    dates, syms, close, qv, rng = load()
    dates = dates[1:]
    bi = syms.index("BTCUSDT")
    ret_all = np.diff(close, axis=0) / close[:-1]
    btc_ret = ret_all[:, bi]
    yrs_all = np.array([d[:4] for d in dates])
    rb, d_oos = to_oos(dates, btc_ret)
    yrs, _ = to_oos(dates, yrs_all)
    print("=" * 100)
    print(f"高收益扫描   样本外 {d_oos[0]} → {d_oos[-1]}  共 {len(d_oos)} 日")
    print(f"对照 BTC 买入持有 年化 {ann(rb) * 100:+.2f}% / MDD {mdd(rb) * 100:.2f}%"
          f"   T-bill 4%")
    print("=" * 100)

    results = []

    # ---------- 方向 1：MTF 共振 ----------
    print("\n[方向 1] MTF 共振：20/60/250 日趋势同向才持仓")
    mom = {}
    for lb in (20, 60, 120, 250):
        m = np.full(len(btc_ret), np.nan)
        for t in range(lb, len(btc_ret)):
            m[t] = np.prod(1 + btc_ret[t - lb + 1:t + 1]) - 1
        mom[lb] = m
    for combo in ((20, 60), (20, 250), (60, 250), (20, 60, 250)):
        sg = np.array([np.sign(np.nan_to_num(mom[lb])) for lb in combo])
        same = (sg == sg[0]).all(axis=0)          # 所有周期同号
        pos = np.where(same, sg[0], 0.0)           # 同向才满仓，否则空仓
        p = pnl_from_pos(pos, btc_ret, COST_SIDE / 2)
        r, _ = to_oos(dates, p)
        results.append(report(f"MTF{combo}", r, yrs))

    # ---------- 方向 2：波动率状态 ----------
    print("\n[方向 2] 波动率状态（rng）：低波加仓 / 高波减仓 / 突破追击")
    rg = rng[1:, bi]        # 与 btc_ret 对齐：ret[t] 对应 t+1 日
    # 用 60 日滚动分位定义波动状态
    vol_state = np.full(len(rg), np.nan)
    for t in range(60, len(rg)):
        w = rg[t - 60:t]
        vol_state[t] = (rg[t] > np.percentile(w, 80))  # 1=高波
    trend = np.sign(np.nan_to_num(mom[60]))
    for name, mult in (("低波1.5x高波0.5x", 1), ("高波1.5x低波0.5x", 2),
                       ("仅低波持仓", 3)):
        if mult == 1:
            scale = np.where(vol_state == 1, 0.5, 1.5)
        elif mult == 2:
            scale = np.where(vol_state == 1, 1.5, 0.5)
        else:
            scale = np.where(vol_state == 1, 0.0, 1.0)
        pos = trend * np.nan_to_num(scale)
        p = pnl_from_pos(pos, btc_ret, COST_SIDE / 2)
        r, _ = to_oos(dates, p)
        results.append(report(f"vol:{name}", r, yrs))
    # 波动率突破追击：rng > 过去20日均值+2σ，顺趋势加仓
    brk = np.zeros(len(rg))
    for t in range(20, len(rg)):
        w = rg[t - 20:t]
        if rg[t] > w.mean() + 2 * w.std():
            brk[t] = 1
    pos = trend * (1 + 2 * brk)
    p = pnl_from_pos(pos, btc_ret, COST_SIDE / 2)
    r, _ = to_oos(dates, p)
    results.append(report("vol:突破加仓", r, yrs))

    # ---------- 方向 3：截面极值集中 ----------
    print("\n[方向 3] 截面极值集中：全池动量TopN多空（对比 A17 的234腿）")
    # 用 qv 过滤流动性：过去30日中位成交额 > 1e6
    close_r = close[:-1]          # 与 ret_all 对齐
    qv_r = qv[:-1]
    ret_r = np.nan_to_num(ret_all, nan=0.0)   # NaN 日无持仓，收益记 0
    valid = np.isfinite(close_r)              # NaN = 未上市/已退市
    n_days, n_sym = close_r.shape
    for lb in (20, 60):
        for N in (5, 10, 20):
            cs = np.full((n_days, n_sym), np.nan)
            for t in range(lb, n_days):
                # 只在窗口内全程有效的标的上算动量
                ok_win = valid[t - lb + 1:t + 1, :].all(axis=0)
                liq = np.nanmedian(qv_r[max(0, t - 30):t, :], axis=0)
                m = np.full(n_sym, np.nan)
                if ok_win.any():
                    cp = close_r[t - lb + 1:t + 1, :]
                    m[ok_win] = cp[-1, ok_win] / cp[0, ok_win] - 1
                m = np.where((liq > 1e6) & np.isfinite(m), m, np.nan)
                cs[t] = m
            pos = np.zeros((n_days, n_sym))
            for t in range(lb, n_days):
                row = cs[t]
                ok = np.isfinite(row)
                idx = np.where(ok)[0]
                if len(idx) < 2 * N:
                    continue
                order = idx[np.argsort(row[idx])]
                pos[t, order[-N:]] = 0.5 / N      # 做多最强 N
                pos[t, order[:N]] = -0.5 / N      # 做空最弱 N
            pos = np.r_[np.zeros((1, n_sym)), pos[:-1]]
            turn = np.abs(np.diff(np.r_[np.zeros((1, n_sym)), pos], axis=0)).sum(axis=1)
            p = (pos * ret_r).sum(axis=1) - turn * COST_SIDE / 2
            r, _ = to_oos(dates, p)
            results.append(report(f"XSec lb{lb} Top{N}", r, yrs))

    # ---------- 汇总 ----------
    print("\n" + "=" * 100)
    cands = [x for x in results if x["pass"]]
    print(f"扫描 {len(results)} 个配置，达到高收益门槛（年化>30% + CI下界>0 + ≥2年为正）: "
          f"{len(cands)}")
    if cands:
        for c in sorted(cands, key=lambda x: -x["ann"]):
            print(f"  ★ {c['tag']}  年化 {c['ann'] * 100:+.1f}%  "
                  f"逐年 {c['yearly']}")
    else:
        print("  无。三个方向里没有任何配置达到高收益且稳健。")
    print("=" * 100)


if __name__ == "__main__":
    main()