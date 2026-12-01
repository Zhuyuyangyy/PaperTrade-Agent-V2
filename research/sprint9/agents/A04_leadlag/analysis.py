"""A04 · 领先滞后分析核心。

三个方法互相印证（**相关 ≠ 因果**，报告措辞已严格区分「预测性」与「因果」）：
  A. 互相关 rho(k)=corr(spot_ret[t], perp_ret[t+k])，k∈[-5,5]
  B. 简化 Granger：滞后 VAR 回归 + F 检验，看「加入对方滞后是否显著改善预测」
  C. VAR(5) 的预测误差方差分解(FEVD) → 信息份额，看谁的冲击解释了对方更多方差
     （另附 |ret| 波动率领先滞后作为稳健性补充）

可执行性是独立的一节：领先必须落在 ≥1 根完整 1m K 线之后才算「可能可执行」，
并把领先秒数与现实撮合/跨市场延迟做倍数比较，最后用 t 收盘确认 → t+1 开盘
成交的无前视回测检验毛边际能否覆盖 16bp 双边成本。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

LAGS = list(range(-5, 6))          # 分钟
VAR_P = 5
HORIZON = 5                        # FEVD 步长
RNG_SEED = 20261201


# ---------------------------------------------------------------------------
# A. 互相关
# ---------------------------------------------------------------------------

def cross_corr(df: pd.DataFrame) -> dict:
    """rho(k) = corr(spot_ret[t], perp_ret[t+k])。

    k>0 ⇔ 现货领先；k<0 ⇔ 永续领先。重叠样本自然相关，所以额外给出
    **按日分组** 的 rho(k) 的均值与 t 统计量（30 个日度观测近似独立），
    避免把「一根 1m 收益的自相关」误当领先。
    """
    d = df.dropna(subset=["s_ret", "p_ret"])
    s = d["s_ret"].values
    p = d["p_ret"].values
    n = len(s)
    days = pd.to_datetime(d.index, unit="ms").normalize()
    out = {}
    for k in LAGS:
        if k >= 0:
            a, b = s[: n - k] if k else s, p[k:]
        else:
            a, b = s[-k:], p[: n + k]
        rho = float(np.corrcoef(a, b)[0, 1])
        # 日度分组 rho
        day_rhos = []
        tmp = pd.DataFrame({"a": a, "b": b,
                            "day": days[-len(a):] if k < 0 else days[: len(a)]})
        for _, g in tmp.groupby("day"):
            if len(g) > 30:
                day_rhos.append(np.corrcoef(g["a"], g["b"])[0, 1])
        day_rhos = np.array(day_rhos)
        tstat = (day_rhos.mean() / (day_rhos.std(ddof=1) / np.sqrt(len(day_rhos)))
                 if len(day_rhos) > 2 else np.nan)
        out[k] = {
            "rho": round(rho, 6),
            "n": int(len(a)),
            "daily_mean_rho": round(float(day_rhos.mean()), 6) if len(day_rhos) else None,
            "daily_t": round(float(tstat), 3) if np.isfinite(tstat) else None,
        }
    # 峰值
    pos = {k: out[k]["rho"] for k in LAGS}
    best_k = max(pos, key=lambda k: abs(pos[k]))
    out["_peak"] = {
        "best_k": best_k,
        "rho_at_best": pos[best_k],
        "rho_at_0": pos[0],
        "rho_at_+1": pos[1],
        "rho_at_-1": pos[-1],
        # 去掉同步项后，非零滞后里绝对值最大的
        "best_nonzero_k": max([k for k in LAGS if k != 0],
                              key=lambda k: abs(pos[k])),
    }
    return out


# ---------------------------------------------------------------------------
# B. 简化 Granger（F 检验）
# ---------------------------------------------------------------------------

def _lagmat(x: np.ndarray, p: int) -> np.ndarray:
    """构造 [x_{t-1},...,x_{t-p}] 设计矩阵，返回与 y_t 对齐的 (T-p, p)。"""
    T = len(x)
    cols = [x[p - i - 1: T - i - 1] for i in range(p)]
    return np.column_stack(cols)


def granger(df: pd.DataFrame, p: int = VAR_P) -> dict:
    """双向 Granger。

    H0: 加入 spot 的 p 阶滞后**不能**改善对 perp 的预测。
    F = ((RSS_r - RSS_u)/p) / (RSS_u/(T-2p-1))。
    在 1m 收益、T≈4万 的量级下，F 检验对微观结构噪声极敏感，极易「显著」，
    所以 **F 显著只说明有预测性，不说明有经济价值**——真正判定看可执行性节。
    """
    d = df.dropna(subset=["s_ret", "p_ret"]).reset_index(drop=True)
    s, pp = d["s_ret"].values, d["p_ret"].values
    T = len(s)
    ones = np.ones(T - p)

    def f_test(y, own, other):
        Xr = np.column_stack([ones, _lagmat(own, p)])
        Xu = np.column_stack([ones, _lagmat(own, p), _lagmat(other, p)])
        yy = y[p:]
        br, *_ = np.linalg.lstsq(Xr, yy, rcond=None)
        bu, *_ = np.linalg.lstsq(Xu, yy, rcond=None)
        rss_r = float(np.sum((yy - Xr @ br) ** 2))
        rss_u = float(np.sum((yy - Xu @ bu) ** 2))
        df1, df2 = p, len(yy) - Xu.shape[1]
        F = ((rss_r - rss_u) / df1) / (rss_u / df2)
        # 用 scipy 拿 p 值
        from scipy.stats import f as fdist
        pval = float(fdist.sf(F, df1, df2))
        return {"F": round(F, 3), "p": pval, "df1": df1, "df2": df2,
                "rss_reduction_pct": round(100 * (rss_r - rss_u) / rss_r, 4)}

    # spot → perp ：other=spot 是否改善 perp 的预测
    spot_to_perp = f_test(pp, pp, s)
    perp_to_spot = f_test(s, s, pp)
    return {
        "lag_p": p,
        "spot_to_perp": spot_to_perp,
        "perp_to_spot": perp_to_spot,
        "stronger_direction": ("spot→perp"
                               if spot_to_perp["F"] > perp_to_spot["F"]
                               else "perp→spot"),
    }


# ---------------------------------------------------------------------------
# C. VAR(5) + FEVD（信息份额）
# ---------------------------------------------------------------------------

def _var_fit(Y: np.ndarray, p: int):
    """最小二乘拟合 VAR(p)。返回 (A_list, c, Sigma, resid)。"""
    T = len(Y)
    X = np.ones((T - p, 1 + 2 * p))
    for i in range(p):
        X[:, 1 + 2 * i: 1 + 2 * i + 2] = Y[p - i - 1: T - i - 1]
    Yt = Y[p:]
    B, *_ = np.linalg.lstsq(X, Yt, rcond=None)   # (1+2p, 2)
    resid = Yt - X @ B
    Sigma = resid.T @ resid / len(Yt)
    c = B[0]
    A = [B[1 + 2 * i: 1 + 2 * i + 2].T for i in range(p)]   # A_i 为 2x2
    return A, c, Sigma, resid


def _companion(A: list[np.ndarray]) -> np.ndarray:
    p = len(A)
    F = np.zeros((2 * p, 2 * p))
    F[:2, :] = np.column_stack(A)
    if p > 1:
        F[2:, :-2] = np.eye(2 * (p - 1))
    return F


def _fevd(A, Sigma, H=5):
    """两种 Cholesky 排序下的 FEVD，返回每个变量在 horizon H 处的份额。"""
    p = len(A)
    F = _companion(A)
    Psi = [np.eye(2 * p)]
    for _ in range(H - 1):
        Psi.append(F @ Psi[-1])
    Psi = [M[:2, :2] for M in Psi]   # 取左上 2x2 块即 MA 系数

    res = {}
    for order in (["spot", "perp"], ["perp", "spot"]):
        perm = [0, 1] if order[0] == "spot" else [1, 0]
        S = Sigma[np.ix_(perm, perm)]
        L = np.linalg.cholesky(S)
        # 变量 i 的 H 步方差
        denom = np.zeros(2)
        for i in range(2):
            acc = 0.0
            for h in range(H):
                acc += (Psi[h] @ Sigma @ Psi[h].T)[i, i]
            denom[i] = acc
        contrib = np.zeros((2, 2))   # contrib[i,j] = 冲击 j 对变量 i 的贡献
        for j in range(2):
            col = L[:, j]
            for i in range(2):
                acc = 0.0
                for h in range(H):
                    v = Psi[h][i, :] @ col
                    acc += v * v
                contrib[i, j] = acc
        share = contrib / denom[:, None]
        # 还原到原始变量名
        idx = {name: k for k, name in enumerate(order)}
        res["_".join(order)] = {
            "spot_var_share_from_spot": round(float(share[idx["spot"], idx["spot"]]), 4),
            "spot_var_share_from_perp": round(float(share[idx["spot"], idx["perp"]]), 4),
            "perp_var_share_from_spot": round(float(share[idx["perp"], idx["spot"]]), 4),
            "perp_var_share_from_perp": round(float(share[idx["perp"], idx["perp"]]), 4),
        }
    return res


def var_infoshare(df: pd.DataFrame, p: int = VAR_P) -> dict:
    d = df.dropna(subset=["s_ret", "p_ret"]).reset_index(drop=True)
    Y = np.column_stack([d["s_ret"].values, d["p_ret"].values])
    # 标准化，避免两个市场波动量级差异主导
    Y = (Y - Y.mean(0)) / Y.std(0)
    A, c, Sigma, resid = _var_fit(Y, p)
    fevd = _fevd(A, Sigma, HORIZON)
    # 用两种排序的平均作为「信息份额」点估计（排序不确定性的折中）
    o1, o2 = fevd["spot_perp"], fevd["perp_spot"]
    perp_from_spot = 0.5 * (o1["perp_var_share_from_spot"] +
                            o2["perp_var_share_from_spot"])
    spot_from_perp = 0.5 * (o1["spot_var_share_from_perp"] +
                            o2["spot_var_share_from_perp"])
    diff = perp_from_spot - spot_from_perp
    # 差值极小（<2 个百分点）时，Cholesky 排序不确定性已盖过信号，不能判方向
    if abs(diff) < 0.02:
        read = "两者信息份额≈50/50，FEVD 不区分方向（排序不确定性主导）"
    elif diff > 0:
        read = "现货冲击略多解释永续方差 → 现货略偏信息源"
    else:
        read = "永续冲击略多解释现货方差 → 永续略偏信息源"
    return {
        "var_p": p,
        "fevd_horizon": HORIZON,
        "fevd_by_ordering": fevd,
        "perp_var_explained_by_spot": round(float(perp_from_spot), 4),
        "spot_var_explained_by_perp": round(float(spot_from_perp), 4),
        "share_diff": round(float(diff), 4),
        "read": read,
    }


def vol_leadlag(df: pd.DataFrame) -> dict:
    """|ret| 的互相关——波动率层面的领先滞后（补充证据）。"""
    d = df.dropna(subset=["s_ret", "p_ret"]).copy()
    d["as"] = d["s_ret"].abs()
    d["ap"] = d["p_ret"].abs()
    s = d["as"].values
    p = d["ap"].values
    n = len(s)
    out = {}
    for k in LAGS:
        if k >= 0:
            a, b = s[: n - k] if k else s, p[k:]
        else:
            a, b = s[-k:], p[: n + k]
        out[k] = round(float(np.corrcoef(a, b)[0, 1]), 6)
    best = max(LAGS, key=lambda k: out[k])
    return {"abs_corr_by_lag": out, "peak_lag": best, "peak_rho": out[best]}


# ---------------------------------------------------------------------------
# 可执行性 / 无前视回测
# ---------------------------------------------------------------------------

def exec_backtest(df: pd.DataFrame, hold_min: int = 1,
                  cost_bp_single: float = 8.0,
                  cost_bp_two_leg: float = 16.0) -> dict:
    """信号在 t 收盘确认 → t+1 开盘进场 → t+1+hold 开盘离场。

    两条实现路径分开算，因为「现货领先永续」到底该怎么交易取决于是否有第二腿：
      1) 单腿（只做永续）：方向 = sign(spot_ret[t])，成本 = 永续往返 8bp
      2) 双腿（空现货 / 多永续做基差收敛）：PnL = perp_ret − spot_ret，
         成本 = 双边往返 16bp。这是任务书给的 16bp 口径。
    收益都用**开盘到开盘**，杜绝同根前视。
    """
    d = df.copy()
    # 严格：t、t+1、t+1+hold 必须逐分钟相邻
    idx = d.index.values
    sidx = pd.Series(idx)
    ok_t1 = np.r_[False, np.diff(idx) == 60_000]
    h_gap_ok = (sidx.shift(-(1 + hold_min)) - sidx.shift(-1)).values == (
        hold_min * 60_000)
    # 构造 t+1 及 t+1+hold 的价格（用 shift，若跨越缺口则置空）
    d["s_open_1"] = d["s_open"].shift(-1)
    d["p_open_1"] = d["p_open"].shift(-1)
    d["p_open_h"] = d["p_open"].shift(-(1 + hold_min))
    d["s_open_h"] = d["s_open"].shift(-(1 + hold_min))
    valid_entry = pd.Series(ok_t1, index=idx)

    # 单腿：永续 close->open 的对数收益
    d["p_fwd"] = np.log(d["p_open_h"] / d["p_open_1"])
    # 双腿：基差（永续-现货）同区间变化
    d["b_fwd"] = (np.log(d["p_open_h"] / d["p_open_1"])
                  - np.log(d["s_open_h"] / d["s_open_1"]))
    d["sig"] = np.sign(d["s_ret"])

    use = d.dropna(subset=["s_ret", "p_fwd", "b_fwd", "sig"]).copy()
    valid = (valid_entry.reindex(use.index).fillna(False).values
             & pd.Series(h_gap_ok, index=idx).reindex(use.index).fillna(False).values)
    use = use[valid]
    # 单腿 PnL
    use["pnl_single_bp"] = use["sig"] * use["p_fwd"] * 1e4
    # 双腿：信号方向做「现货→永续收敛」：多头永续/空头现货
    use["pnl_two_bp"] = use["sig"] * use["b_fwd"] * 1e4

    def stats(x, cost):
        x = x.dropna()
        if len(x) < 100:
            return {"n": int(len(x)), "gross_bp": None, "net_bp": None,
                    "hit": None, "t": None}
        mu = float(x.mean())
        sd = float(x.std(ddof=1))
        t = mu / (sd / np.sqrt(len(x)))
        return {
            "n": int(len(x)),
            "gross_bp": round(mu, 4),
            "net_bp": round(mu - cost, 4),
            "hit": round(float((x > 0).mean()), 4),
            "t": round(float(t), 2),
        }

    return {
        "hold_min": hold_min,
        "cost_bp_single": cost_bp_single,
        "cost_bp_two_leg": cost_bp_two_leg,
        "single_leg_perp": stats(use["pnl_single_bp"], cost_bp_single),
        "two_leg_basis": stats(use["pnl_two_bp"], cost_bp_two_leg),
        "n_trades": int(len(use)),
    }


def exec_margin(lead_seconds: float, latency_ms: tuple = (100, 500)) -> dict:
    """领先窗口 vs 现实延迟的倍数。"""
    lat_s = (latency_ms[0] / 1000, latency_ms[1] / 1000)
    return {
        "lead_seconds": lead_seconds,
        "latency_ms": list(latency_ms),
        "margin_vs_100ms": round(lead_seconds / lat_s[0], 2) if lead_seconds else None,
        "margin_vs_500ms": round(lead_seconds / lat_s[1], 2) if lead_seconds else None,
        "is_full_bar": lead_seconds >= 60,
    }
