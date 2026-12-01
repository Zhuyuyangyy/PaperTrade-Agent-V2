"""对 A16 的分层多空做归因诊断 —— 在相信 11bp/日 之前必须先排除四种假象。

## 要回答的问题

1. **分年稳定性**：这是 2020-2021 小币牛市一次性产物，还是每一年都有？
2. **流动性下限敏感性**：把 MIN_QV 从 $100k 抬到 $10M，还剩多少？
   （低流动性多头是可成交性最可疑的部分）
3. **是不是「垃圾币 beta」**：LOW 腿对 BTC 的 beta 多少？对冲后还剩多少？
4. **成本敏感性**：低流动性腿的真实往返成本远不止 8bp。

## 判定标准（写死在跑之前）

- 若某一年贡献 >60% 总收益 → 标记 REGIME_CONCENTRATED，不允许当作稳定 alpha
- 若 MIN_QV=$10M 时收益衰减 >70% → 标记 LIQUIDITY_ARTIFACT
- 若对 BTC beta 对冲后 CI 跨 0 → 标记 BETA_EXPLAINED
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
TMP = SPRINT / "_tmp"
OUT = SPRINT / "_out"


def load():
    z = np.load(TMP / "panel.npz", allow_pickle=True)
    return z["dates"], z["symbols"], z["close"], z["qv"]


def nw_t(x, lag=5):
    x = x[np.isfinite(x)]
    n = x.size
    if n < 10:
        return float("nan")
    m, d = x.mean(), x - x.mean()
    s = (d @ d) / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2 * (1 - k / (lag + 1)) * (d[k:] @ d[:-k]) / n
    return float(m / np.sqrt(max(s, 1e-18) / n))


def boot_ci(x, block=21, nb=1500, seed=11):
    x = x[np.isfinite(x)]
    n = x.size
    if n < block * 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    k = int(np.ceil(n / block))
    st = rng.integers(0, n - block, size=(nb, k))
    m = np.empty(nb)
    for i in range(nb):
        m[i] = x[(st[i][:, None] + np.arange(block)).ravel()[:n]].mean()
    return float(np.quantile(m, 0.025)), float(np.quantile(m, 0.975))


def tercile_ls(close, qv, min_qv: float, lookback: int = 1,
               sign: int = -1) -> tuple[np.ndarray, np.ndarray]:
    n_d, n_s = close.shape
    ret = np.full_like(close, np.nan, dtype=np.float64)
    ret[1:] = close[1:] / close[:-1] - 1
    ret = np.clip(ret, -0.9, 3.0)
    log_qv = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan, dtype=np.float64)
    for t in range(20, n_d):
        adv[t] = np.nanmean(log_qv[t - 20:t], axis=0)
    sig = np.full_like(close, np.nan, dtype=np.float64)
    if lookback == 1:
        sig[1:] = sign * ret[:-1]
    else:
        for t in range(lookback, n_d):
            sig[t] = sign * (close[t] / close[t - lookback] - 1)

    ls = np.full(n_d, np.nan)
    nlow = np.full(n_d, np.nan)
    for t in range(max(lookback, 21), n_d - 1):
        a = adv[t]
        ok = (np.isfinite(sig[t]) & np.isfinite(a) & (qv[t] >= min_qv)
              & np.isfinite(ret[t + 1]))
        if ok.sum() < 30:
            continue
        idx = np.where(ok)[0]
        q = a[idx]
        lo, hi = np.quantile(q, [1 / 3, 2 / 3])
        low, high = idx[q <= lo], idx[q >= hi]
        if low.size < 3 or high.size < 3:
            continue
        w = np.zeros(n_s)
        w[low] = 1 / low.size
        w[high] = -1 / high.size
        ls[t] = float(np.nansum(w * ret[t + 1]))
        nlow[t] = low.size
    return ls, nlow


def main() -> None:
    dates, syms, close, qv = load()
    n_d = len(dates)
    ret = np.full_like(close, np.nan, dtype=np.float64)
    ret[1:] = close[1:] / close[:-1] - 1
    ret = np.clip(ret, -0.9, 3.0)

    # BTC 作为市场代理
    btc_i = int(np.where(syms == "BTCUSDT")[0][0]) if "BTCUSDT" in syms else 0
    btc = ret[:, btc_i]

    res = {"diagnostics": {}}

    # ---- 1. 分年稳定性（基线：min_qv=1e5） ----
    base, nlow = tercile_ls(close, qv, 1e5)
    years = np.array([d[:4] for d in dates])
    per_year = {}
    for y in sorted(set(years)):
        m = (years == y) & np.isfinite(base)
        if m.sum() < 30:
            continue
        per_year[y] = {
            "days": int(m.sum()),
            "mean_bp": round(float(np.nanmean(base[m])) * 1e4, 3),
            "total_pct": round(float(np.nansum(base[m])) * 100, 2),
        }
    tot = sum(v["total_pct"] for v in per_year.values())
    res["diagnostics"]["by_year"] = per_year
    res["diagnostics"]["year_total_pct"] = round(tot, 2)
    if tot != 0:
        top = max(per_year.items(), key=lambda kv: abs(kv[1]["total_pct"]))
        res["diagnostics"]["top_year_share"] = {
            "year": top[0], "share": round(abs(top[1]["total_pct"] / tot), 3)}
        res["diagnostics"]["regime_concentrated"] = bool(
            abs(top[1]["total_pct"] / tot) > 0.6)

    # ---- 2. 流动性下限敏感性 ----
    sens = {}
    for cap in [1e5, 1e6, 1e7, 3e7]:
        s, nl = tercile_ls(close, qv, cap)
        v = s[np.isfinite(s)]
        if v.size < 60:
            sens[f"min_qv_{int(cap)}"] = {"status": "INSUFFICIENT"}
            continue
        lo_ci, hi_ci = boot_ci(v)
        sens[f"min_qv_{int(cap)}"] = {
            "n_days": int(v.size),
            "mean_bp": round(float(v.mean()) * 1e4, 3),
            "t_nw": round(nw_t(v), 2),
            "ci95_bp": [round(lo_ci * 1e4, 3), round(hi_ci * 1e4, 3)],
            "avg_n_low_leg": round(float(np.nanmean(nl)), 1),
        }
    res["diagnostics"]["liquidity_sensitivity"] = sens

    # ---- 3. 对 BTC 的 beta ----
    m = np.isfinite(base) & np.isfinite(btc)
    x, y = btc[m], base[m]
    if x.size > 100:
        X = np.column_stack([np.ones(x.size), x])
        coef, *_ = np.linalg.lstsq(X, y, rcond=None)
        resid = y - X @ coef
        res["diagnostics"]["btc_beta"] = {
            "beta": round(float(coef[1]), 4),
            "alpha_bp_day": round(float(coef[0]) * 1e4, 3),
            "alpha_t_nw": round(nw_t(resid), 2),
            "corr": round(float(np.corrcoef(x, y)[0, 1]), 4),
            "n": int(x.size),
        }
        lo_ci, hi_ci = boot_ci(resid)
        res["diagnostics"]["btc_beta"]["alpha_ci95_bp"] = [
            round(lo_ci * 1e4, 3), round(hi_ci * 1e4, 3)]
        res["diagnostics"]["beta_explained"] = bool(lo_ci < 0)

    # ---- 4. 成本敏感性（往返） ----
    v = base[np.isfinite(base)]
    cost_tbl = {}
    for rnd_bp in [8, 20, 50, 100, 200]:
        # 半仓换手 × 往返成本；平均换手按日 0.0443 实测
        to = 0.0443 * 2          # 双腿
        drag = to * (rnd_bp / 1e4) / 2
        cost_tbl[f"roundtrip_{rnd_bp}bp"] = {
            "mean_net_bp": round(float(v.mean()) * 1e4 - drag * 1e4, 3)}
    res["diagnostics"]["cost_sensitivity"] = cost_tbl

    p = OUT / "A16_diagnostics.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=1))
    print("written", p)


if __name__ == "__main__":
    main()