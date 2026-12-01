"""A03 核心引擎：分钟级短期反转 / 动量衰减曲线 + 成本可行性 + 日线对照。

## 口径（预注册，跑之前定死，不看了结果再改）

1. **信号在 t 根收盘确认**，**t+1 根开盘成交**，持 h 根后在 **t+1+h 根开盘**平仓。
   绝不同根成交，绝不使用 t+1 及之后的任何信息构造 t 时刻的信号。
2. 信号全部是**纯价格 + 成交量**，不碰 MA/RSI/MACD 的参数网格。
3. 交易成本按**往返**计（4 / 8 / 16 bp 三档），一笔完整交易（开+平）扣一次。
4. 显著性用**按天聚合**后的日 PnL 序列算 t 值，避免 h 根重叠持仓把 t 值灌水。
5. 全部收益以 bp 表示（1bp = 1e-4）。

## 信号定义

| 名称 | 定义 | 方向 |
|---|---|---|
| `rev_n` | 过去 n 根累计收益 `c_t/c_{t-n}-1` 取负 | 反转（做反向） |
| `volshock` | `|r_t| > 3σ_t`（σ 为过去 60 根单根收益标准差）时触发，方向 `-sign(r_t)` | 冲击恢复 |
| `volrev` | `rev_5` 只在 `v_t > 2·mean(v_{t-60..t-1})` 时开仓 | 放量反转 |

`rev_n` 的仓位取 `-sign(cumret_n)`（满仓恒定名义），这样每笔成本可比；
分位数组合用连续的 `-cumret_n` 排序。
"""
from __future__ import annotations

import numpy as np

BP = 1e4

# 预注册参数（不许看结果后改）
REV_HORIZONS = [1, 3, 5, 15, 30]
FWD_HORIZONS = [1, 2, 3, 5, 10, 15, 30]
VOL_LOOKBACK = 60
SHOCK_MULT = 3.0
VOLUME_MULT = 2.0


# ---------------------------------------------------------------------------
# 序列装配
# ---------------------------------------------------------------------------

def build_series(day_rows: list[list[list[float]]]) -> dict:
    """把按天的行列表拼成一条连续序列，标出缺口。"""
    t, o, h, l, c, v, tbv, day = [], [], [], [], [], [], [], []
    for di, rows in enumerate(day_rows):
        for r in rows:
            t.append(r[0]); o.append(r[1]); h.append(r[2])
            l.append(r[3]); c.append(r[4]); v.append(r[5])
            tbv.append(r[6] if len(r) > 6 else np.nan)
            day.append(di)
    t = np.asarray(t, dtype=np.int64)
    arr = dict(t=t,
               o=np.asarray(o, float), h=np.asarray(h, float),
               l=np.asarray(l, float), c=np.asarray(c, float),
               v=np.asarray(v, float), tbv=np.asarray(tbv, float),
               day=np.asarray(day, np.int32))
    cont = np.zeros(len(t), bool)
    cont[1:] = (np.diff(t) == 60_000)
    arr["cont"] = cont
    return arr


def rolling_contig(cont: np.ndarray, n: int) -> np.ndarray:
    """ok[i] = 第 i-n+1 .. i 个相邻标记全为真（即 i-n..i 连续 n+1 根）。"""
    L = len(cont)
    ok = np.zeros(L, bool)
    if L <= n:
        return ok
    ok[n:] = True
    for k in range(1, n + 1):
        ok[n:] &= cont[k: L - n + k]
    return ok


# ---------------------------------------------------------------------------
# 前瞻收益（严格 t+1 开盘进、t+1+h 开盘出）
# ---------------------------------------------------------------------------

def fwd_ret_bp(arr: dict, h: int) -> np.ndarray:
    """out[i] = o[i+1+h]/o[i+1]-1（bp）。要求 i..i+1+h 全连续。"""
    o, cont = arr["o"], arr["cont"]
    N = len(o)
    out = np.full(N, np.nan)
    if N <= h + 2:
        return out
    i = np.arange(0, N - h - 1)            # i+1+h <= N-1
    mask = np.ones(len(i), bool)
    for k in range(1, h + 2):              # cont[i+1] .. cont[i+h+1]
        mask &= cont[i + k]
    ii = i[mask]
    out[ii] = (o[ii + 1 + h] / o[ii + 1] - 1.0) * BP
    return out


def ret_1_bp(arr: dict) -> np.ndarray:
    c = arr["c"]
    out = np.full(len(c), np.nan)
    out[1:] = (c[1:] / c[:-1] - 1.0) * BP
    out[~arr["cont"]] = np.nan
    return out


# ---------------------------------------------------------------------------
# 信号
# ---------------------------------------------------------------------------

def sig_rev(arr: dict, n: int) -> tuple[np.ndarray, np.ndarray]:
    """过去 n 根累计收益取负。返回 (连续信号=-cumret, 仓位=-sign)。"""
    c, cont = arr["c"], arr["cont"]
    N = len(c)
    cum = np.full(N, np.nan)
    ok = rolling_contig(cont, n)
    idx = np.arange(N)[ok]
    cum[idx] = c[idx] / c[idx - n] - 1.0
    sig = -cum
    return sig, np.sign(sig)


def sig_volshock(arr: dict) -> tuple[np.ndarray, np.ndarray]:
    """|r_t| > 3σ_t 时反向。σ 用过去 60 根（不含当根）。"""
    r = ret_1_bp(arr)
    N = len(r)
    sigma = np.full(N, np.nan)
    for i in range(VOL_LOOKBACK, N):
        w = r[i - VOL_LOOKBACK:i]
        w = w[~np.isnan(w)]
        if len(w) > VOL_LOOKBACK // 2:
            sigma[i] = np.std(w, ddof=1)
    hit = (~np.isnan(r)) & (~np.isnan(sigma)) & (np.abs(r) > SHOCK_MULT * sigma)
    sig = np.full(N, np.nan)
    sig[hit] = -np.sign(r[hit]) * np.abs(r[hit]) / sigma[hit]
    pos = np.zeros(N)
    pos[hit] = -np.sign(r[hit])
    return sig, pos


def sig_volrev(arr: dict, n: int = 5) -> tuple[np.ndarray, np.ndarray]:
    """n 根反转，只在当根量 > 2 倍过去 60 根均量时开仓。"""
    c, v, cont = arr["c"], arr["v"], arr["cont"]
    N = len(c)
    cum = np.full(N, np.nan)
    ok = rolling_contig(cont, n)
    idx = np.arange(N)[ok]
    cum[idx] = c[idx] / c[idx - n] - 1.0
    sig = -cum
    vm = np.full(N, np.nan)
    for i in range(VOL_LOOKBACK, N):
        m = np.mean(v[i - VOL_LOOKBACK:i])
        if m > 0:
            vm[i] = v[i] / m
    pos = np.where((vm > VOLUME_MULT) & (~np.isnan(sig)), np.sign(sig), 0.0)
    return sig, pos


# ---------------------------------------------------------------------------
# 单信号 × 单持仓期的评估
# ---------------------------------------------------------------------------

def newey_west_se(x: np.ndarray, lag: int) -> float | None:
    """NW 长期方差的标准误（Bartlett 核）。x 是残差（已去均值）。"""
    x = np.asarray(x, float)
    x = x[~np.isnan(x)]
    N = len(x)
    if N < 20 or lag < 1:
        return None
    d = x - x.mean()
    g0 = float(np.mean(d * d))
    s = g0
    for l in range(1, min(lag, N - 1) + 1):
        w = 1.0 - l / (lag + 1.0)
        s += 2.0 * w * float(np.mean(d[l:] * d[:-l]))
    if s <= 0:
        return None
    return float(np.sqrt(s / N))

def evaluate(arr: dict, pos: np.ndarray, sig: np.ndarray, h: int,
             stride: int = 1) -> dict:
    """返回该 (信号, h) 的毛收益 / 分档净收益 / t 值 / 命中率。

    `stride=h` 时只取不重叠的样本（日线 h=10 天、只有 1151 根 → 重叠样本
    的有效自由度只有 N/10，聚类标准误救不回来，必须显式去重叠）。
    """
    fwd = fwd_ret_bp(arr, h)
    tradable = (~np.isnan(fwd)) & np.isfinite(pos) & (pos != 0)
    if stride > 1:
        keep = np.zeros(len(pos), bool)
        keep[np.flatnonzero(tradable)[::stride]] = True
        tradable = keep
    n = int(tradable.sum())
    res = dict(h=h, n_trades=n)
    if n < 30:
        res.update(gross_bp=None, note="样本不足")
        return res

    pnl = pos[tradable] * fwd[tradable]        # 每笔 bp
    gross = float(np.mean(pnl))
    res["gross_bp"] = gross
    res["gross_per_bar_bp"] = gross / h
    res["buy_hold_bp"] = float(np.mean(fwd[tradable]))   # 同期买入持有
    res["median_bp"] = float(np.median(pnl))
    res["hit_rate"] = float(np.mean(pnl > 0))
    res["std_bp"] = float(np.std(pnl, ddof=1))
    res["sharpe_per_trade"] = gross / res["std_bp"] if res["std_bp"] > 0 else None
    # —— C1 教训：仓位若长期偏一边，PnL 里混着方向性 beta。
    # 去均值仓位（零平均净暴露）后剩下的才是纯择时能力。
    m_pos = float(np.mean(pos[tradable]))
    res["mean_pos"] = m_pos
    res["gross_demeaned_bp"] = float(np.mean((pos[tradable] - m_pos) * fwd[tradable]))
    # —— 真正按 C1 的口径做 beta 调整：把策略 PnL 对同期市场收益回归，
    #    截距（alpha）才是剥离方向暴露后的择时能力。
    #    pnl_i = a + b * fwd_i + e_i
    x = fwd[tradable]
    if np.var(x, ddof=1) > 0:
        beta = float(np.cov(pnl, x, ddof=1)[0, 1] / np.var(x, ddof=1))
    else:
        beta = 0.0
    res["beta"] = beta
    res["alpha_bp"] = gross - beta * float(np.mean(x))
    for c in (4, 8, 16):
        res[f"net_bp_{c}"] = gross - c
        res[f"net_demeaned_bp_{c}"] = res["gross_demeaned_bp"] - c
        res[f"net_alpha_bp_{c}"] = res["alpha_bp"] - c
    # —— 换手率：连续持仓（每根重新评估方向）时，只有「方向翻转」才付一次往返。
    #    注意单位：turnover_rate 是**每根**的翻转概率，持 h 根期间期望翻转
    #    h × turnover_rate 次，所以成本要乘 h，不能直接用一次。
    ti = np.flatnonzero(tradable)
    prev = np.where(ti > 0, pos[np.maximum(ti - 1, 0)], 0.0)  # 首根视为新建仓
    flip = (prev != pos[ti])
    res["turnover_rate"] = float(np.mean(flip)) if len(ti) else None
    res["flips_per_trade"] = (res["turnover_rate"] * h
                              if res["turnover_rate"] is not None else None)
    for c in (4, 8, 16):
        res[f"net_turnover_bp_{c}"] = gross - c * (res["flips_per_trade"] or 0)
    # 重叠持仓会让逐笔 t 值虚高：改用**按天聚类**的稳健标准误。
    #   Var(mean) = Σ_g (Σ_{i∈g} e_i)^2 / N^2,  e_i = x_i - mean
    d = arr["day"][tradable]
    e = pnl - gross
    N = len(pnl)
    sums = np.zeros(int(arr["day"].max()) + 1)
    np.add.at(sums, d, e)
    clustered_var = float(np.sum(sums ** 2)) / (N ** 2)
    res["se_clustered_bp"] = float(np.sqrt(clustered_var))
    res["t_clustered"] = (gross / np.sqrt(clustered_var)
                          if clustered_var > 0 else None)
    res["t_naive"] = (gross / (np.std(pnl, ddof=1) / np.sqrt(N))
                      if res["std_bp"] > 0 else None)
    # Newey-West：h 根重叠持仓会让残差自相关到 h-1 阶，日线上按天聚类救不了
    # （一天就是一个样本），必须用 NW 修正方差，否则 t 值虚高约 sqrt(h) 倍。
    res["se_nw_bp"] = newey_west_se(pnl - beta * x, lag=max(h, 1))
    res["t_nw"] = (res["alpha_bp"] / res["se_nw_bp"]
                   if res["se_nw_bp"] and res["se_nw_bp"] > 0 else None)
    res["n_days"] = int((np.bincount(d) > 0).sum())
    # alpha 的聚类 t 值（同样的按天聚类公式）
    ae = pnl - beta * x - res["alpha_bp"]
    asums = np.zeros(int(arr["day"].max()) + 1)
    np.add.at(asums, d, ae)
    avar = float(np.sum(asums ** 2)) / (N ** 2)
    res["t_alpha_clustered"] = (res["alpha_bp"] / np.sqrt(avar)
                                if avar > 0 else None)
    return res


def quintiles(arr: dict, sig: np.ndarray, h: int, q: int = 5,
              pos_mask: np.ndarray | None = None) -> dict | None:
    """按连续信号值分 q 组，看每组的平均前瞻收益是否单调。

    `rev` 系列信号 = -cumret，所以 **q5 = 过去跌得最狠 → 反转预期最强**。
    合成多空组合 = 做多 q5 + 做空 q1，毛收益 = q5_mean - q1_mean。
    `pos_mask`：条件信号（如 volrev）只在真正开仓的样本里分组，否则分组
    和普通反转完全一样，没有意义。
    """
    fwd = fwd_ret_bp(arr, h)
    ok = (~np.isnan(fwd)) & (~np.isnan(sig))
    if pos_mask is not None:
        ok &= pos_mask
    s, f = sig[ok], fwd[ok]
    if len(s) < q * 50:
        return None
    # 用 rank 切分，避免信号含大量相同值（volrev 有大量 0）时边界塌陷
    r = np.argsort(np.argsort(s), kind="stable") / max(len(s) - 1, 1)
    bucket = np.minimum((r * q).astype(int), q - 1)
    out = {}
    for b in range(q):
        m = bucket == b
        if m.sum() > 0:
            out[f"q{b + 1}"] = dict(mean_bp=float(np.mean(f[m])),
                                    n=int(m.sum()),
                                    sig_lo=float(np.min(s[m])),
                                    sig_hi=float(np.max(s[m])))
    if len(out) < q:
        return None
    out["ls_q5_minus_q1_bp"] = out[f"q{q}"]["mean_bp"] - out["q1"]["mean_bp"]
    return out


# ---------------------------------------------------------------------------
# 日线对照
# ---------------------------------------------------------------------------

def load_daily_csv(path: str) -> dict:
    """读 `t,o,h,l,c,v` 日线，装配成与分钟一致的 arr（cont 全真）。"""
    import csv
    t, o, h, l, c, v = [], [], [], [], [], []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            t.append(int(row["t"]))
            o.append(float(row["o"])); h.append(float(row["h"]))
            l.append(float(row["l"])); c.append(float(row["c"]))
            v.append(float(row["v"]))
    t = np.asarray(t, np.int64)
    arr = dict(t=t, o=np.asarray(o, float), h=np.asarray(h, float),
               l=np.asarray(l, float), c=np.asarray(c, float),
               v=np.asarray(v, float),
               tbv=np.full(len(t), np.nan, float),
               day=np.arange(len(t), dtype=np.int32))
    cont = np.ones(len(t), bool)
    cont[0] = False
    # 日线若中间缺天，标 false
    gaps = np.diff(t) > 86_400_000 * 1.5
    cont[1:] &= ~gaps
    arr["cont"] = cont
    return arr
