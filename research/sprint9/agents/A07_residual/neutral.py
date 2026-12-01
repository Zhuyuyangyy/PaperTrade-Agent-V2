"""三种「中性」口径 + 组合回测。

## 为什么必须把三种中性分开

任务书要求区分这三者，不是学术洁癖 —— 它们在加密货币上**差得非常远**：

| 口径 | 约束 | 实际效果 |
|---|---|---|
| 名义金额中性 | Σwᵢ = 0 | 多空金额相等。**beta 照样很大**，因为空的那边往往是低 beta 币 |
| Delta 中性 | Σwᵢ·βᵢ^{BTC} = 0 | 只杀掉对 BTC 的一阶暴露 |
| Beta 中性 | Σwᵢ·Bᵢₖ = 0（k=1..K） | 杀掉模型全部 K 个因子暴露 |

「名义中性 ≠ beta 中性」是这类研究最常见的错误来源：
一个 7 多 8 空的组合名义上净额为零，实际 beta 可能是 +0.6。
**唯一能验证的办法是事后把组合收益对因子回归，量出来。**

所以本模块对每个组合都报 `ex_post_beta`（实测），而不是声称的值。

## 执行口径

信号在 t 日收盘确定 → t+1 日开盘成交 → 持有到下一次调仓的开盘。
收益用**开盘到开盘**（`O[t+2]/O[t+1]-1`），成本按换手率收 4bp。
这与 `strategy_lab/core.py` 的严格成交口径一致（信号收盘确认→次开成交），
差别只在于组合每日调仓、单币策略按信号翻转调仓。
"""

from __future__ import annotations

import numpy as np

FEE_RATE = 0.0004      # 与 strategy_lab/core.py 一致：4bp taker


# ---------------------------------------------------------------------------
# 信号
# ---------------------------------------------------------------------------

def resid_momentum(resid: np.ndarray, n: int) -> np.ndarray:
    """残差动量信号：`sign(Σ_{j=t-n+1..t} resid_j)`。

    `resid` 是 T×N 的**PIT 残差**（t 行只用到 t 日及之前的信息），
    所以 t 行的信号在 t 日收盘时完全可知。

    前 n 天或残差不足 n 个有效值时给 0（空仓），**不用部分窗口凑数** ——
    用部分窗口会让早期样本的信号方差远大于后期，和后期样本不可比。
    """
    T, N = resid.shape
    x = np.where(np.isfinite(resid), resid, 0.0)
    ok = np.isfinite(resid).astype(float)
    cx = np.vstack([np.zeros((1, N)), np.cumsum(x, axis=0)])
    co = np.vstack([np.zeros((1, N)), np.cumsum(ok, axis=0)])

    sig = np.zeros((T, N))
    for t in range(T):
        lo = t + 1 - n
        if lo < 0:
            continue
        ssum = cx[t + 1] - cx[lo]
        cnt = co[t + 1] - co[lo]
        good = cnt >= n
        s = np.sign(ssum)
        sig[t] = np.where(good, s, 0.0)
    return sig


# ---------------------------------------------------------------------------
# 三种中性权重
# ---------------------------------------------------------------------------

def w_notional(s: np.ndarray) -> np.ndarray:
    """名义金额中性：Σw = 0（多空金额相等），但不控制 beta。"""
    return s - s.mean()


def w_delta(s: np.ndarray, beta_btc: np.ndarray) -> np.ndarray:
    """Delta 中性：Σ wᵢ·βᵢ^{BTC} = 0。

    做法是把信号对 beta 向量做正交投影：`w = s − β(β's)/(β'β)`。
    这保证约束**精确成立**（不是迭代逼近），但也意味着
    如果信号本身和 beta 高度相关，投影后会剩不下什么。
    """
    bb = float(beta_btc @ beta_btc)
    if bb <= 1e-12:
        return w_notional(s)
    return s - beta_btc * (float(beta_btc @ s) / bb)


def w_beta(s: np.ndarray, B: np.ndarray) -> np.ndarray:
    """Beta 中性：对模型全部 K 个因子，Σ wᵢ·Bᵢₖ = 0。

    `w = s − B(B'B)⁺B's`，把信号投影到因子载荷张成的子空间的正交补上。
    用 pinv 而不是 inv：15 个币的相关性常年在 0.8 以上，
    `B'B` 接近奇异是常态而不是异常，用 inv 会放大数值误差。

    **注意：这个约束只保证「按模型载荷」中性。** 模型本身是错的
    （比如 M1 只有 BTC，漏掉了 ETH 的独立beta），残余暴露依然存在。
    这正是我们要量的东西，不是要掩盖的东西。
    """
    G = B.T @ B
    return s - B @ (np.linalg.pinv(G) @ (B.T @ s))


def normalize_gross(w: np.ndarray, gross: float = 1.0) -> np.ndarray:
    """把总敞口 Σ|w| 归一到 `gross`。

    三种中性口径都用**同一个总敞口**，否则比较的就不是「中性口径」，
    而是「谁的杠杆更大」。归一化是线性变换，不会破坏 Σw=0 或 Σw·B=0。
    """
    g = float(np.abs(w).sum())
    if g <= 1e-12:
        return np.zeros_like(w)
    return w * (gross / g)


NEUTRALITY = ("notional", "delta", "beta")


def build_weight_vector(sig_t: np.ndarray, active: np.ndarray,
                        beta_btc_t: np.ndarray, load_t: np.ndarray,
                        kind: str) -> np.ndarray:
    """给定 t 日信号，返回长度 N 的权重向量。"""
    N = len(sig_t)
    idx = np.flatnonzero(active)
    w_full = np.zeros(N)
    if len(idx) == 0:
        return w_full
    s = sig_t[idx]
    if not np.any(s):
        return w_full

    if kind == "notional":
        w = w_notional(s)
    elif kind == "delta":
        w = w_delta(s, beta_btc_t[idx])
    elif kind == "beta":
        w = w_beta(s, load_t[idx])
    else:
        raise ValueError(kind)

    w_full[idx] = normalize_gross(w)
    return w_full


# ---------------------------------------------------------------------------
# 组合回测（开盘到开盘，严格口径）
# ---------------------------------------------------------------------------

def open_to_open(panel) -> np.ndarray:
    """`A[i] = O[i+1]/O[i] - 1`。t 日收盘定的权重，吃的是 A[t+1]。"""
    opens = np.column_stack(
        [[c["o"] for c in panel.candles[s]] for s in panel.symbols])
    A = np.full_like(opens, np.nan)
    A[:-1] = opens[1:] / opens[:-1] - 1.0
    return A


def backtest_weights(W: np.ndarray, panel, fee: float = FEE_RATE
                     ) -> tuple[np.ndarray, np.ndarray]:
    """按日调仓组合回测。

    - `W[t]` 在 t 日收盘确定 → t+1 日**开盘**成交
    - 持有到 t+2 日开盘，收益 `O[t+2]/O[t+1]-1`
    - 成本 = fee × 换手率（Σ|W[t]−W[t−1]|）

    返回 (port_ret: T, turnover: T)，前两位为 0。
    """
    A = open_to_open(panel)
    T, N = W.shape
    port = np.zeros(T)
    turn = np.zeros(T)
    prev = np.zeros(N)
    for t in range(T - 1):
        w = W[t]
        turn[t] = float(np.abs(w - prev).sum())
        # t 日收盘定权重 → t+1 开盘成交 → 吃 A[t+1]
        port[t] = float(w @ np.nan_to_num(A[t + 1])) - fee * turn[t]
        prev = w
    return port, turn


# ---------------------------------------------------------------------------
# 事后 beta（唯一能验证「中性」的办法）
# ---------------------------------------------------------------------------

def ex_post_betas(port: np.ndarray, factors: np.ndarray,
                  names: list[str]) -> dict:
    """把组合收益对因子做全样本回归，量出**实际**残余暴露。

    这里是**故意**用全样本的：它只是诊断（「这个组合实际上暴露了多少」），
    不参与任何信号计算，所以不构成前视。
    如果这段代码被拿去构造权重，那就是前视——所以它只在报告路径上出现。
    """
    m = np.isfinite(port) & np.isfinite(factors).all(axis=1)
    y = port[m]
    X = np.column_stack([np.ones(m.sum()), factors[m]])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ coef
    dof = max(1, len(y) - X.shape[1])
    s2 = float(resid @ resid) / dof
    try:
        cov = s2 * np.linalg.inv(X.T @ X)
        se = np.sqrt(np.diag(cov))
    except np.linalg.LinAlgError:
        se = np.full(X.shape[1], np.nan)
    out = {}
    for j, nm in enumerate(names, start=1):
        tstat = float(coef[j] / se[j]) if se[j] > 0 else float("nan")
        out[nm] = {"beta": round(float(coef[j]), 4),
                   "se": round(float(se[j]), 4),
                   "t": round(tstat, 2)}
    out["alpha_daily_bp"] = round(float(coef[0]) * 1e4, 3)
    out["r2"] = round(1.0 - float(resid @ resid)
                      / max(1e-18, float(((y - y.mean()) ** 2).sum())), 4)
    return out


def perf_stats(port: np.ndarray, live_from: int) -> dict:
    """组合业绩：年化、Sharpe、日胜率。"""
    x = port[live_from:]
    x = x[np.isfinite(x)]
    if len(x) < 30:
        return {"n_days": int(len(x))}
    mu = float(x.mean())
    sd = float(x.std(ddof=1))
    return {
        "n_days": int(len(x)),
        "mean_daily_bp": round(mu * 1e4, 3),
        "ann_ret_pct": round(mu * 365 * 100, 2),
        "ann_vol_pct": round(sd * np.sqrt(365) * 100, 2),
        "sharpe": round(mu / sd * np.sqrt(365), 2) if sd > 0 else None,
        "hit_rate": round(float((x > 0).mean()), 3),
    }
