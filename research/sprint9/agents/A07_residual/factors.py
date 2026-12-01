"""三个因子模型，**全部用滚动前视窗口估计**。

## 这条线唯一不能破的约束

t 日的 beta、载荷、标准化参数，只能来自 `[t-W, t-1]` 的 **W=250** 天窗口。

**为什么这是本题的核心而不是细节**：整个实验的目的是「剥离因子后还看不看得见信号」。
如果剥离用的 beta 本身是全样本估计的，那它已经包含了 t 日之后的信息——
等于用未来的关系去修正过去的收益，残差会被人为压小，
残差动量看起来「干净」，而这个「干净」完全来自前视。

所以本模块的每个函数都只读 `arr[:t]`，并且 `check_pit()` 会用
「截断未来数据后重算，结果必须逐位相同」来实测这一点。

## 三个模型

| 模型 | 因子 | 说明 |
|---|---|---|
| M1 | BTC 单因子 | 市场因子。最粗，但最不容易过拟合 |
| M2 | BTC + ETH | 加第二个大币，捕捉「大盘 vs 主流」的差异 |
| M3 | 前 3 个主成分 | 数据驱动，不预设谁是市场 |

M3 的载荷从 15 币相关矩阵的特征分解得到；PC 得分用**窗口内的均值/标准差**
把 t 日收益标准化后投影到载荷上（同样是 PIT 的）。

## 一个容易忽略的点：残差的单位

M3 的残差天然落在「标准化」单位里。为了让三个模型的残差可以横向比较，
本模块统一把 M3 残差**乘回窗口标准差**，全部还原成**原始收益单位**。
否则 M3 的残差量级比 M1/M2 小一个数量级，
「净收益」「实际 beta」这些数字在模型之间就没有可比性。
"""

from __future__ import annotations

import numpy as np

WINDOW = 250          # 滚动窗口长度（交易日）
PCA_K = 3             # M3 的主成分个数


# ---------------------------------------------------------------------------
# 单因子 / 多因子滚动 OLS
# ---------------------------------------------------------------------------

def rolling_ols(y: np.ndarray, X: np.ndarray,
                window: int = WINDOW) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """滚动 OLS：`y_t = a_t + b_t·X_t + e_t`。

    参数（a_t, b_t）用 `[t-window, t-1]` 的窗口估计，**绝不含 t 日**。
    残差 `e_t = y_t - a_t - b_t·X_t` 用 t 日实现值算 —— 这是 PIT 允许的，
    因为 t 日收盘时 a_t/b_t 和 y_t/X_t 都已知。

    返回 (beta: T×K, alpha: T, resid: T)。前 window 行为 nan。
    """
    y = np.asarray(y, dtype=float)
    X = np.atleast_2d(np.asarray(X, dtype=float))
    if X.shape[0] != len(y):
        X = X.T
    T = len(y)
    K = X.shape[1]
    beta = np.full((T, K), np.nan)
    alpha = np.full(T, np.nan)
    resid = np.full(T, np.nan)
    ones = np.ones(window)
    for t in range(window, T):
        Xw = np.column_stack([ones, X[t - window:t]])
        yw = y[t - window:t]
        if not np.isfinite(yw).all() or not np.isfinite(Xw).all():
            continue
        coef, *_ = np.linalg.lstsq(Xw, yw, rcond=None)
        a, b = coef[0], coef[1:]
        alpha[t] = a
        beta[t] = b
        resid[t] = y[t] - a - float(X[t] @ b)
    return beta, alpha, resid


# ---------------------------------------------------------------------------
# 滚动 PCA
# ---------------------------------------------------------------------------

class PcaFactor:
    """滚动 PCA 因子模型的估计结果。

    `loadings[t]` 是 k×N（行=成分，列=币），t 日的载荷来自 `[t-W, t-1]`。
    `scores[t]` 是 k 维 PC 得分（t 日实现值，用窗口参数标准化后投影）。
    `resid[t, i]` 是**原始收益单位**的残差。
    """

    __slots__ = ("loadings", "scores", "resid", "sd", "mu", "window", "k")

    def __init__(self, loadings, scores, resid, sd, mu, window, k):
        self.loadings = loadings
        self.scores = scores
        self.resid = resid
        self.sd = sd
        self.mu = mu
        self.window = window
        self.k = k


def rolling_pca(rets: np.ndarray, window: int = WINDOW, k: int = PCA_K,
                anchors: list[int] | None = None) -> PcaFactor:
    """滚动 PCA。

    `anchors` 指定每个主成分的**符号基准列**（默认 PC1←BTC、PC2←ETH）。
    不做符号对齐的话，同一份载荷在不同窗口可能整体翻号，
    PC 得分序列会在零附近随机跳变 —— 后面按 PC 做的 beta 报告就毫无意义。
    """
    T, N = rets.shape
    loadings = np.full((T, k, N), np.nan)
    scores = np.full((T, k), np.nan)
    resid = np.full((T, N), np.nan)
    sd_arr = np.full((T, N), np.nan)
    mu_arr = np.full((T, N), np.nan)

    if anchors is None:
        anchors = [0, 1] + [0] * (k - 2)

    for t in range(window, T):
        Wm = rets[t - window:t]
        if not np.isfinite(Wm).all():
            continue
        mu = Wm.mean(axis=0)
        sd = Wm.std(axis=0, ddof=1)
        sd = np.where(sd <= 0, 1.0, sd)
        Z = (Wm - mu) / sd
        C = (Z.T @ Z) / (window - 1)
        val, vec = np.linalg.eigh(C)            # 升序
        order = np.argsort(val)[::-1][:k]
        L = vec[:, order].T.copy()               # k×N

        # 符号对齐：PC_j 在 anchor 币上的载荷必须为正
        for j in range(k):
            ai = anchors[j] if j < len(anchors) else anchors[-1]
            if L[j, ai] < 0:
                L[j] *= -1.0
        # PC3 没有天然 anchor（既不是 BTC 也不是 ETH），
        # 用「该成分上绝对值最大的币」当基准，保证确定性
        if k >= 3:
            am = int(np.argmax(np.abs(L[2])))
            if L[2, am] < 0:
                L[2] *= -1.0

        z = (rets[t] - mu) / sd
        f = L @ z                                 # k 维 PC 得分

        loadings[t] = L
        scores[t] = f
        sd_arr[t] = sd
        mu_arr[t] = mu
        # 标准化空间的残差 → 乘回 sd 还原为原始收益单位
        resid[t] = (z - L.T @ f) * sd

    return PcaFactor(loadings, scores, resid, sd_arr, mu_arr, window, k)


# ---------------------------------------------------------------------------
# 三个模型的统一封装
# ---------------------------------------------------------------------------

class FactorModel:
    """一个因子模型的容器：给「某币的残差收益」和「组合层面的载荷矩阵」。

    `loadings[t]` 是 N×K 的**收益单位**载荷：
    币 i 对因子 k 的暴露，满足 `r_i ≈ Σ_k B[i,k]·F_k`。
    单因子/多因子模型直接用 OLS beta；PCA 用 `载荷 × 窗口 sd`。
    """

    __slots__ = ("name", "desc", "factor_rets", "loadings", "resid",
                 "window", "k", "tradable")

    def __init__(self, name, desc, factor_rets, loadings, resid, window, k,
                 tradable):
        self.name = name
        self.desc = desc
        self.factor_rets = factor_rets      # T×K
        self.loadings = loadings            # T×N×K
        self.resid = resid                  # T×N
        self.window = window
        self.k = k
        # M1 里 BTC 对自身残差恒为 0，**不能进横截面池**——
        # 它没有信号可言，放进池子会被 demean 无端分到权重。
        self.tradable = tradable            # bool[N]

    def betas(self, t: int) -> np.ndarray:
        """t 日的 N×K 载荷（PIT 估计值）。"""
        return self.loadings[t]

    def valid_from(self) -> int:
        return self.window

    def summary(self) -> dict:
        b = self.loadings[self.window:]
        out = {"name": self.name, "desc": self.desc, "k": self.k,
               "window": self.window,
               "mean_abs_resid_bp": float(np.nanmean(np.abs(self.resid)) * 1e4)}
        for j in range(self.k):
            col = b[:, :, j]
            out[f"loading_{j + 1}"] = {
                "mean": float(np.nanmean(col)),
                "sd_across_time": float(np.nanmean(np.nanstd(col, axis=0))),
            }
        return out


def build_model(name: str, panel) -> FactorModel:
    """按名字构造因子模型。全部 PIT。"""
    rets = panel.rets
    T, N = rets.shape
    syms = panel.symbols
    tradable = np.ones(N, dtype=bool)

    if name == "M1":
        i_btc = syms.index("BTCUSDT")
        x = rets[:, i_btc]
        # 对 BTC 自己，beta 恒为 1、残差恒为 0 —— 显式处理，避免 1e-16 噪声
        beta = np.full((T, N), np.nan)
        resid = np.full((T, N), np.nan)
        for i in range(N):
            if i == i_btc:
                resid[:, i] = 0.0
                beta[WINDOW:, i] = 1.0
                continue
            b, _a, e = rolling_ols(rets[:, i], x.reshape(-1, 1))
            beta[:, i] = b[:, 0]
            resid[:, i] = e
        loadings = beta[:, :, None]
        factor_rets = x.reshape(-1, 1)
        desc = "单因子（BTC）"
        tradable[i_btc] = False          # 自己不能和自己残差化

    elif name == "M2":
        i_btc, i_eth = syms.index("BTCUSDT"), syms.index("ETHUSDT")
        X = rets[:, [i_btc, i_eth]]
        beta = np.full((T, N, 2), np.nan)
        resid = np.full((T, N), np.nan)
        for i in range(N):
            b, _a, e = rolling_ols(rets[:, i], X)
            beta[:, i, :] = b
            resid[:, i] = e
        loadings = beta
        factor_rets = X
        desc = "双因子（BTC+ETH）"

    elif name == "M3":
        pf = rolling_pca(rets, WINDOW, PCA_K)
        # PCA 载荷换算成收益单位：b_ik = L[k,i] * sd_i(t)
        loadings = np.transpose(pf.loadings, (0, 2, 1)) * pf.sd[:, :, None]
        resid = pf.resid
        factor_rets = pf.scores
        desc = f"PCA 前 {PCA_K} 个主成分"

    else:
        raise ValueError(f"未知因子模型 {name}")

    return FactorModel(name, desc, factor_rets, loadings, resid, WINDOW,
                       {"M1": 1, "M2": 2, "M3": PCA_K}[name], tradable)


# ---------------------------------------------------------------------------
# PIT 自检
# ---------------------------------------------------------------------------

def check_pit(name: str, panel, cut: int = 120) -> dict:
    """截断未来数据后重算，**重叠区间必须逐位相同**。

    这是本模块最重要的一段代码：它是「不许把全样本 beta 当因子暴露」
    这条硬约束的**唯一实测证据**。口头声明没有用，必须跑出来。
    """
    full = build_model(name, panel)
    truncated = _truncate(panel, cut)
    part = build_model(name, truncated)

    T2 = part.resid.shape[0]
    a = full.resid[:T2]
    b = part.resid[:T2]
    m = np.isfinite(a) & np.isfinite(b)
    max_resid_diff = float(np.abs(a[m] - b[m]).max()) if m.any() else 0.0

    la = full.loadings[:T2]
    lb = part.loadings[:T2]
    m2 = np.isfinite(la) & np.isfinite(lb)
    max_load_diff = float(np.abs(la[m2] - lb[m2]).max()) if m2.any() else 0.0

    ok = max_resid_diff < 1e-10 and max_load_diff < 1e-10
    return {"model": name, "cut_bars": cut, "compared_bars": int(T2),
            "max_abs_diff_resid": max_resid_diff,
            "max_abs_diff_loading": max_load_diff,
            "pit_pass": bool(ok)}


def _truncate(panel, cut: int):
    """返回砍掉最后 `cut` 天的面板副本（只用于 PIT 自检）。"""
    from .panel import Panel
    keep = panel.n_days - cut
    dates = panel.dates[:keep]
    candles = {s: panel.candles[s][:keep] for s in panel.symbols}
    return Panel(symbols=list(panel.symbols), dates=dates, candles=candles)
