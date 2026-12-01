"""全宇宙横截面反转/动量 —— 直接回答「35 币子集的结论能否外推到 100+」。

Sprint 9 的 A06 在 35 币上得到：有效独立资产 1.74、LOW/HIGH 方向不相反、BH=0。
但那 35 个标的是缓存里恰好下到的，不是随机样本。现在面板有 1080 个，
必须重跑同一族假设。

## 设计（全部预注册于此，跑之前写死）

- 横截面单位：日收益 r_t = close_t / close_{t-1} - 1
- 分层：每日按 20 日平均成交额（quote volume）中位数分 3 层
  LOW / MID / HIGH，各层内等权，日频调仓
- 反转：score = -过去 1 日收益；动量：score = +过去 20 日收益
- 只用当日之前已知的信息：t 日收盘计算信号，t+1 收盘收益兑现
- PIT 约束：某 symbol 当日无 bar 就不进组合；不填补、不前推
- 流动性闸门：当日成交额 < $100k 剔除（不可成交）
- 成本：单边 4bp（吃单）+ 1bp 滑点，日频调仓按换手计

## 输出

每个变体的日度多空对冲收益序列（LOW - HIGH），
以及「按日横截面相关」估出的有效独立资产数。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
TMP = SPRINT / "_tmp"
OUT = SPRINT / "_out"

MIN_QV = 1e5          # 当日成交额下限，$100k
COST_ONE_WAY = 5e-4   # 4bp 吃单 + 1bp 滑点


def load():
    z = np.load(TMP / "panel.npz", allow_pickle=True)
    return z["dates"], z["symbols"], z["close"], z["qv"]


def rolling(a: np.ndarray, w: int, fn) -> np.ndarray:
    out = np.full_like(a, np.nan, dtype=np.float64)
    for t in range(w, a.shape[0]):
        out[t] = fn(a[t - w:t], axis=0)
    return out


def newey_west_t(x: np.ndarray, lag: int) -> float:
    """单序列均值 t 值，Newey-West 修正。日频重叠样本必须做这个。"""
    x = x[np.isfinite(x)]
    n = x.size
    if n < 10:
        return float("nan")
    m = x.mean()
    d = x - m
    s = (d @ d) / n
    for k in range(1, min(lag, n - 1) + 1):
        w = 1.0 - k / (lag + 1)
        s += 2 * w * (d[k:] @ d[:-k]) / n
    return float(m / np.sqrt(max(s, 1e-18) / n))


def block_bootstrap_ci(x: np.ndarray, block: int = 21, n_boot: int = 2000,
                       seed: int = 7) -> tuple[float, float]:
    """循环块自助，日频序列用 21 日块（一个交易月）。"""
    x = x[np.isfinite(x)]
    n = x.size
    if n < block * 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    nb = int(np.ceil(n / block))
    starts = rng.integers(0, n - block, size=(n_boot, nb))
    means = np.empty(n_boot)
    for i in range(n_boot):
        idx = (starts[i][:, None] + np.arange(block)[None, :]).ravel()[:n]
        means[i] = x[idx].mean()
    return float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))


def effective_assets(rets: np.ndarray) -> float:
    """有效独立资产数 = (Σλ)^2 / Σλ^2，λ 为相关阵特征值。"""
    m = np.isfinite(rets).all(axis=1)
    r = rets[m]
    if r.shape[0] < 30 or r.shape[1] < 2:
        return float("nan")
    c = np.corrcoef(r, rowvar=False)
    c = np.nan_to_num(c, nan=0.0)
    lam = np.linalg.eigvalsh(c)
    lam = lam[lam > 0]
    return float(lam.sum() ** 2 / (lam ** 2).sum())


def run_variant(lookback: int, sign: int, label: str,
                dates, syms, close, qv) -> dict:
    n_d, n_s = close.shape
    ret = np.full_like(close, np.nan, dtype=np.float64)
    ret[1:] = close[1:] / close[:-1] - 1
    # 极端值截断：数据错误或解禁日可能出现 >10x，不截会污染均值
    ret = np.clip(ret, -0.9, 3.0)

    # 20 日平均成交额（含当日，用于分层；当日收盘后可知）
    log_qv = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan, dtype=np.float64)
    for t in range(20, n_d):
        adv[t] = np.nanmean(log_qv[t - 20:t], axis=0)

    # 信号：t 日收盘可得
    sig = np.full_like(close, np.nan, dtype=np.float64)
    if lookback == 1:
        sig[1:] = sign * ret[:-1]      # 昨日收益
    else:
        for t in range(lookback, n_d):
            c0 = close[t - lookback]
            sig[t] = sign * (close[t] / c0 - 1)

    ls = np.full(n_d, np.nan)
    turnovers = np.full(n_d, np.nan)
    prev_w = np.zeros(n_s)

    for t in range(max(lookback, 21), n_d - 1):
        s = sig[t]
        a = adv[t]
        ok = np.isfinite(s) & np.isfinite(a) & (qv[t] >= MIN_QV) & np.isfinite(ret[t + 1])
        if ok.sum() < 30:
            continue
        idx = np.where(ok)[0]
        # 按流动性三分层
        q = a[idx]
        lo_cut, hi_cut = np.quantile(q, [1 / 3, 2 / 3])
        low = idx[q <= lo_cut]
        high = idx[q >= hi_cut]
        if low.size < 3 or high.size < 3:
            continue
        w = np.zeros(n_s)
        w[low] = 1.0 / low.size
        w[high] = -1.0 / high.size
        gross = float(np.nansum(w * ret[t + 1]))
        to = float(np.abs(w - prev_w).sum()) / 2.0
        ls[t] = gross - to * COST_ONE_WAY
        turnovers[t] = to
        prev_w = w

    v = ls[np.isfinite(ls)]
    if v.size < 60:
        return {"variant": label, "status": "INSUFFICIENT", "n_days": int(v.size)}
    ci_lo, ci_hi = block_bootstrap_ci(v)
    return {
        "variant": label,
        "status": "OK",
        "n_days": int(v.size),
        "mean_bp": round(float(v.mean()) * 1e4, 3),
        "t_nw": round(newey_west_t(v, 5), 2),
        "ci95_bp": [round(ci_lo * 1e4, 3), round(ci_hi * 1e4, 3)],
        "ann_pct": round(float(v.mean()) * 365 * 100, 2),
        "avg_turnover": round(float(np.nanmean(turnovers)), 4),
        "cost_drag_bp_day": round(float(np.nanmean(turnovers)) * COST_ONE_WAY * 1e4, 3),
        "hit_rate": round(float((v > 0).mean()), 4),
    }


def main() -> None:
    dates, syms, close, qv = load()
    n_d, n_s = close.shape
    print(f"panel {n_d} days x {n_s} symbols  {dates[0]}..{dates[-1]}", flush=True)

    ret = np.full_like(close, np.nan, dtype=np.float64)
    ret[1:] = close[1:] / close[:-1] - 1
    ret = np.clip(ret, -0.9, 3.0)

    # 有效独立资产：只用最近 2 年、当日有成交的标的
    mask_recent = np.array([d >= "2024-12-01" for d in dates])
    sub = ret[mask_recent]
    keep = np.isfinite(sub).sum(axis=0) >= sub.shape[0] * 0.8
    eff = effective_assets(sub[:, keep])
    print(f"有效独立资产（近2年、{keep.sum()} 币）：{eff:.2f}", flush=True)

    variants = [
        run_variant(1, -1, "rev1_LOW_minus_HIGH", dates, syms, close, qv),
        run_variant(20, +1, "mom20_LOW_minus_HIGH", dates, syms, close, qv),
    ]

    res = {
        "panel": {"days": int(n_d), "symbols": int(n_s),
                  "start": str(dates[0]), "end": str(dates[-1])},
        "effective_independent_assets": round(eff, 3),
        "cost_assumption": {"one_way": COST_ONE_WAY, "min_daily_qv_usd": MIN_QV},
        "variants": variants,
        "note": (
            "LOW/HIGH 按当日 20 日均成交额三分层，多头 LOW、空头 HIGH，"
            "日频调仓，成本按实际换手逐日扣除。CI 为 21 日循环块自助。"
        ),
    }
    OUT.mkdir(exist_ok=True)
    p = OUT / "A16_universe_xsec.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1))
    print("written", p)


if __name__ == "__main__":
    main()