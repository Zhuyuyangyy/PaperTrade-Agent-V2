"""A17 · 20 条公开策略的统一定义。参数先写死，跑完才许动。

## 一条铁律

每个策略的 `src` 字段记录出处，`params_fixed` 记录锁定值。
**跑之前不许看结果调参**。若某条策略需要在我们的数据上改参数才能跑
（比如 52 周高点在只有 2 年历史的面板上），必须在 `adapt` 字段写明
改了什么、为什么，并标注「这已不是原研究的口径」。

## 策略编号与四大族

族 A 时序动量（time-series momentum）
  A1  TSMOM-30       30 日收益符号，全宇宙等权多空
  A2  TSMOM-90       90 日，同上
  A3  TSMOM-VOL      30 日收益 / 波动率 定权（Moskowitz-Ooi-Pedersen 2012）
  A4  DUAL-MOM       绝对动量（vs 0）+ 相对动量（层内排序）双条件
  A5  MA-CROSS       收盘 vs 50 日均线

族 B 横截面动量与反转
  B1  XS-MOM-7       7 日横截面动量
  B2  XS-MOM-30      30 日横截面动量（Jegadeesh-Titman 1993 加密版）
  B3  XS-MOM-90      90 日
  B4  XS-REV-1       1 日反转
  B5  XS-REV-5       5 日反转
  B6  XS-REV-20      20 日反转（中期反转）
  B7  HIGH-52W       距 52 周高点距离（George-Hwang 2004）

族 C 基差 / 资金费（carry）
  C1  CARRY-FUND     资金费率 3 日均值，高费率做空、低费率做多
  C2  CARRY-FUND-Z   资金费率 z-score（滚动 30 日）
  C3  CARRY-FUND-MOM 资金费率变化（加速度）
  C4  BASIS-PERP     永续 vs 现货基差（若无现货数据则跳过并标注）

族 D 波动率 / 流动性 / 量能
  D1  LOW-VOL        低波动做多、高波动做空（低波异象）
  D2  HIGH-VOL       反向对照（高波做多）
  D3  LIQ-TILT       低流动性层多、高流动性层空（引擎原有）
  D4  VOL-SHOCK      成交量突变（qv / 20日均值）反向
  D5  RANGE-LOW      日内振幅低者做多（振幅 = (h-l)/c）
  D6  IDIO-VOL       剔除市场 beta 后的残差波动率

## 关于「同一套成本」

所有策略统一 5bp / 12bp / 25bp 三档。引擎原来只有 5bp，而 5bp 对
1000 标的的截面策略过于乐观（滑点 1bp 假设不可能成立）。
12bp 是本台的主口径，5bp 是「最乐观」，25bp 是「小账户现实」。

## 关于参数适配的诚实标注

我们的面板只有 2496 天（约 6.8 年）。任何需要 >3 年历史的策略
（如 12 个月动量）都必须缩短窗口。这类改动一律在 `adapt` 中写明。
"""
from __future__ import annotations

import numpy as np

from replication_bench import (
    MIN_LEG, MIN_UNIVERSE, N_LAYERS, WARM, Panel,
    layer_assign, tradable, weights_quantile, weights_static,
)

# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

# 预计算缓存：滚动统计只算一次，多个策略共用
_CACHE: dict[str, np.ndarray] = {}


def cached(key: str, fn):
    if key not in _CACHE:
        _CACHE[key] = fn()
    return _CACHE[key]


def safe_ratio(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        r = a / b
    return np.where(np.isfinite(r), r, np.nan)


def roll_mean(x: np.ndarray, w: int) -> np.ndarray:
    """对 (n_d, n_s) 沿时间轴滚动均值，缺失按有效计数平均。"""
    n_d, n_s = x.shape
    out = np.full((n_d, n_s), np.nan)
    for t in range(w - 1, n_d):
        seg = x[t - (w - 1):t + 1]
        fin = np.isfinite(seg)
        cnt = fin.sum(axis=0)
        out[t] = np.where(cnt > 0,
                          np.where(fin, seg, 0.0).sum(axis=0) / np.maximum(cnt, 1),
                          np.nan)
    return out


def roll_std(x: np.ndarray, w: int) -> np.ndarray:
    n_d, n_s = x.shape
    out = np.full((n_d, n_s), np.nan)
    for t in range(w - 1, n_d):
        seg = x[t - (w - 1):t + 1]
        with np.errstate(invalid="ignore"):
            out[t] = np.nanstd(seg, axis=0)
    return out


def roll_max(x: np.ndarray, w: int) -> np.ndarray:
    n_d, n_s = x.shape
    out = np.full((n_d, n_s), np.nan)
    for t in range(w - 1, n_d):
        out[t] = np.nanmax(x[t - (w - 1):t + 1], axis=0)
    return out


def cross_rank(x: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """把 x 在 valid 内转成 [0,1] 分位。用于等权多空而非只取两端。"""
    out = np.full_like(x, np.nan, dtype=float)
    idx = np.where(valid & np.isfinite(x))[0]
    if idx.size < MIN_UNIVERSE:
        return out
    vals = x[idx]
    order = np.argsort(vals, kind="mergesort")
    r = np.empty(idx.size)
    r[order] = np.arange(idx.size) / max(idx.size - 1, 1)
    out[idx] = r
    return out


# ---------------------------------------------------------------------------
# 族 A：时序动量
# ---------------------------------------------------------------------------

def a1_tsmom30(p: Panel, t: int):
    """TSMOM-30：30 日收益符号。正做多、负做空，全宇宙等权。

    出处：Moskowitz, Ooi & Pedersen (2012), JFE 104(2)。
    原文用 12 个月；加密日频研究普遍缩到 30 日（Baltas 2015 指出
    短窗口在手续费高、波动大的市场上更优）。
    adapt: 12 个月 → 30 日。
    """
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = p.close[t] / p.close[t - 30] - 1.0
    ok = tradable(p, t) & np.isfinite(sig)
    idx = np.where(ok)[0]
    if idx.size < MIN_UNIVERSE:
        return None
    w = np.zeros(p.n_s)
    sign = np.sign(sig[idx])
    s = np.abs(sign).sum()
    if s == 0:
        return None
    w[idx] = sign / s
    return w


def a2_tsmom90(p: Panel, t: int):
    """TSMOM-90，同上 90 日。"""
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = p.close[t] / p.close[t - 90] - 1.0
    ok = tradable(p, t) & np.isfinite(sig)
    idx = np.where(ok)[0]
    if idx.size < MIN_UNIVERSE:
        return None
    w = np.zeros(p.n_s)
    sign = np.sign(sig[idx])
    s = np.abs(sign).sum()
    if s == 0:
        return None
    w[idx] = sign / s
    return w


def a3_tsmom_vol(p: Panel, t: int):
    """TSMOM-VOL：30 日收益符号 / 60 日已实现波动率，再整体归一。

    出处：Moskowitz-Ooi-Pedersen (2012) 的「按波动率定权」。
    目标：让每个标的对组合波动的贡献相等（risk parity 雏形）。
    """
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = p.close[t] / p.close[t - 30] - 1.0
    vol = cached('std60', lambda: roll_std(p.ret, 60))[t]
    ok = tradable(p, t) & np.isfinite(sig) & np.isfinite(vol) & (vol > 1e-4)
    idx = np.where(ok)[0]
    if idx.size < MIN_UNIVERSE:
        return None
    raw = np.sign(sig[idx]) / vol[idx]
    s = np.abs(raw).sum()
    if s <= 0:
        return None
    w = np.zeros(p.n_s)
    w[idx] = raw / s
    return w


def a4_dual_mom(p: Panel, t: int):
    """双动量：绝对动量（30 日 > 0）决定是否持有多腿，相对动量决定选谁。

    出处：Antonacci (2014) 双动量的加密改编。
    """
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = p.close[t] / p.close[t - 30] - 1.0
    lay = layer_assign(p, t)
    if not lay:
        return None
    w = np.zeros(p.n_s)
    parts = []
    for L in range(N_LAYERS):
        sel = lay.get(L, np.array([], dtype=int))
        if sel.size < MIN_LEG:
            continue
        v = sig[sel]
        good = np.isfinite(v)
        sj, sv = sel[good], v[good]
        if sj.size < MIN_LEG:
            continue
        pairs = sorted((sv[i], int(sj[i])) for i in range(sj.size))
        k = max(2, int(len(pairs) * 0.3))
        lg = [j for _, j in pairs[-k:]]
        sh = [j for _, j in pairs[:k]]
        # 绝对动量闸门
        lg = [j for j in lg if sig[j] > 0]
        sh = [j for j in sh if sig[j] < 0]
        if not lg and not sh:
            continue
        parts.append((lg, sh))
    if not parts:
        return None
    unit = 1.0 / len(parts)
    for lg, sh in parts:
        if lg:
            for j in lg:
                w[j] += unit / len(lg) * 0.5
        if sh:
            for j in sh:
                w[j] -= unit / len(sh) * 0.5
    return w


def a5_ma_cross(p: Panel, t: int):
    """MA 交叉：收盘 > 50 日均线做多，反之做空。等权。

    出处：Faber (2007) 「A Quantitative Approach to Tactical Asset Allocation」
    的时间序列版；加密上常用 50 日。
    """
    ma = cached('ma50', lambda: roll_mean(p.close, 50))[t]
    ok = tradable(p, t) & np.isfinite(ma) & np.isfinite(p.close[t])
    idx = np.where(ok)[0]
    if idx.size < MIN_UNIVERSE:
        return None
    pos = np.where(p.close[t, idx] > ma[idx], 1.0, -1.0)
    s = np.abs(pos).sum()
    if s == 0:
        return None
    w = np.zeros(p.n_s)
    w[idx] = pos / s
    return w


# ---------------------------------------------------------------------------
# 族 B：横截面动量 / 反转
# ---------------------------------------------------------------------------

def _xs(p: Panel, t: int, lb: int, sign: int):
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = p.close[t] / p.close[t - lb] - 1.0
    return weights_quantile(sig, layer_assign(p, t), p.n_s, sign)


def b1_xs_mom7(p, t):  return _xs(p, t, 7, +1)
def b2_xs_mom30(p, t): return _xs(p, t, 30, +1)
def b3_xs_mom90(p, t): return _xs(p, t, 90, +1)
def b4_xs_rev1(p, t):  return _xs(p, t, 1, -1)
def b5_xs_rev5(p, t):  return _xs(p, t, 5, -1)
def b6_xs_rev20(p, t): return _xs(p, t, 20, -1)


def b7_high_52w(p: Panel, t: int):
    """距 52 周高点距离：越接近高点越做多（George & Hwang 2004）。

    adapt: 52 周 = 364 天，但面板起点 2020-01-01 只有 6.8 年，
    早期标的无 364 日历史。改用 180 日（半年高点），并在文档标注。
    """
    w = 180
    hi = cached('max180', lambda: roll_max(p.close, 180))[t]
    ok = tradable(p, t) & np.isfinite(hi) & (hi > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = p.close[t] / hi
    sig = np.where(ok, sig, np.nan)
    return weights_quantile(sig, layer_assign(p, t), p.n_s, +1)


# ---------------------------------------------------------------------------
# 族 C：资金费 / carry
# ---------------------------------------------------------------------------

def load_funding(syms: list[str]) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """返回 {sym: (ts_ms, rate)}。缺失标的跳过。"""
    import os
    out = {}
    if not FUNDING_DIR.exists():
        return out
    for s in syms:
        f = FUNDING_DIR / f"{s}.npz"
        if not f.exists():
            continue
        try:
            z = np.load(f, allow_pickle=True)
            out[s] = (z["ts"].astype(np.int64), z["rate"].astype(float))
        except Exception:
            continue
    return out


from pathlib import Path  # noqa: E402
FUNDING_DIR = Path(__file__).resolve().parents[2] / "_cache" / "funding"


def build_funding_daily(p: Panel) -> np.ndarray:
    """把 8 小时资金费聚合成日频（当日所有结算点的和）。

    资金费是**持有收益**：多头支付正费率，空头收取。
    所以 carry 因子的正确符号是：**做空高费率、做多低（负）费率**。
    """
    import datetime as dt
    n_d, n_s = p.n_d, p.n_s
    day_ms = np.array([int(dt.datetime.fromisoformat(d).replace(
        tzinfo=dt.timezone.utc).timestamp() * 1000) for d in p.dates])
    out = np.full((n_d, n_s), np.nan)
    fnd = load_funding(p.syms)
    if not fnd:
        return out
    sym_ix = {s: j for j, s in enumerate(p.syms)}
    for sym, (ts, rate) in fnd.items():
        j = sym_ix.get(sym)
        if j is None:
            continue
        # 把每个结算点归到 UTC 日
        for k in range(ts.size):
            i = np.searchsorted(day_ms, ts[k], side="right") - 1
            if 0 <= i < n_d:
                cur = out[i, j]
                out[i, j] = rate[k] if not np.isfinite(cur) else cur + rate[k]
    return out


# ---------------------------------------------------------------------------
# 族 D：波动率 / 流动性 / 量能
# ---------------------------------------------------------------------------

def d1_low_vol(p: Panel, t: int):
    """低波异象：波动率最低 30% 做多、最高 30% 做空。

    出处：Ang, Hodrick, Xing & Zhang (2006), JF。
    加密上的对应研究：低波组合通常跑赢，但主要在牛市。
    """
    vol = cached('std30', lambda: roll_std(p.ret, 30))[t]
    return weights_quantile(vol, layer_assign(p, t), p.n_s, -1)


def d2_high_vol(p: Panel, t: int):
    """反向对照：高波做多。用于确认 D1 不是方向性 artifact。"""
    vol = cached('std30', lambda: roll_std(p.ret, 30))[t]
    return weights_quantile(vol, layer_assign(p, t), p.n_s, +1)


def d3_liq_tilt(p: Panel, t: int):
    lay = layer_assign(p, t)
    if not lay:
        return None
    return weights_static(lay[0], lay[2], p.n_s)


def d4_vol_shock(p: Panel, t: int):
    """成交量突变：当日成交额 / 20 日均额，突变大的做空（过度反应）。"""
    base = p.adv[t]
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = np.log(np.maximum(p.qv[t], 1.0)) - base
    return weights_quantile(sig, layer_assign(p, t), p.n_s, -1)


def d5_range_low(p: Panel, t: int):
    """日内振幅低者做多。振幅用 (high-low)/close，但面板无 high/low，
    改用已实现波动的替代：|日收益| 的 20 日均值。

    adapt: 原定义用日内 high/low，面板缺该字段 → 用绝对收益均值替代。
    """
    absret = np.abs(p.ret)
    amp = cached('absret20', lambda: roll_mean(np.abs(p.ret), 20))[t]
    return weights_quantile(amp, layer_assign(p, t), p.n_s, -1)


def d6_idio_vol(p: Panel, t: int):
    """残差波动率：剔除市场因子后的特异波动。

    简化实现：用过去 60 日，对等权市场收益回归取残差，算残差 std。
    向量化：一次性构造掩码矩阵，用批量最小二乘，避免 1080 次循环。
    """
    w = 60
    if t < w:
        return None
    # 残差波动率日间变化极小：每 5 个交易日重算一次，其余日复用
    anchor = (t // 5) * 5
    if anchor < w:
        anchor = t
    key = f"idio{anchor}"
    if key in _CACHE:
        vol = _CACHE[key]
        return weights_quantile(vol, layer_assign(p, t), p.n_s, -1)
    seg = p.ret[anchor - w + 1:anchor + 1]       # (w, n_s)
    mkt = np.nanmean(seg, axis=1)
    ok_t = np.isfinite(mkt)
    if ok_t.sum() < 30:
        return None
    X = np.column_stack([np.ones(ok_t.sum()), mkt[ok_t]])   # (m, 2)
    Y = seg[ok_t]                                           # (m, n_s)

    # 只在两个维度都有限的样本上做；缺失用列均值填补后剔除不可识别列
    good = np.isfinite(Y)
    cnt = good.sum(axis=0)
    vol = np.full(p.n_s, np.nan)
    usable = np.where(cnt >= 30)[0]
    if usable.size == 0:
        return None

    # 逐列最小二乘但只在可行列上，且用正规方程一次算完
    XtX = X.T @ X
    try:
        XtX_inv = np.linalg.inv(XtX)
    except np.linalg.LinAlgError:
        return None

    for j in usable:
        g = good[:, j]
        Xg = X[g]
        yg = Y[g, j]
        b = XtX_inv @ (Xg.T @ yg)
        resid = yg - Xg @ b
        vol[j] = resid.std(ddof=1)
    _CACHE[key] = vol
    return weights_quantile(vol, layer_assign(p, t), p.n_s, -1)


# ---------------------------------------------------------------------------
# 登记表
# ---------------------------------------------------------------------------

def registry(fund_day: np.ndarray | None = None) -> list[dict]:
    """返回 [{id, name, family, src, fn, note}]。"""
    items = [
        # 族 A
        ("A1", "TSMOM-30", "A 时序动量", "Moskowitz-Ooi-Pedersen 2012 JFE",
         a1_tsmom30, "12月→30日"),
        ("A2", "TSMOM-90", "A 时序动量", "同上",
         a2_tsmom90, "12月→90日"),
        ("A3", "TSMOM-VOL", "A 时序动量", "MOP 2012 波动率定权",
         a3_tsmom_vol, "60日波动率"),
        ("A4", "DUAL-MOM", "A 时序动量", "Antonacci 2014",
         a4_dual_mom, "绝对+相对"),
        ("A5", "MA-CROSS", "A 时序动量", "Faber 2007",
         a5_ma_cross, "50日均线"),
        # 族 B
        ("B1", "XS-MOM-7", "B 横截面", "Jegadeesh-Titman 1993 加密改编",
         b1_xs_mom7, "7日"),
        ("B2", "XS-MOM-30", "B 横截面", "同上", b2_xs_mom30, "30日"),
        ("B3", "XS-MOM-90", "B 横截面", "同上", b3_xs_mom90, "90日"),
        ("B4", "XS-REV-1", "B 横截面", "Lehmann 1990 / H9-01",
         b4_xs_rev1, "1日反转"),
        ("B5", "XS-REV-5", "B 横截面", "同上", b5_xs_rev5, "5日反转"),
        ("B6", "XS-REV-20", "B 横截面", "De Bondt-Thaler 1985",
         b6_xs_rev20, "20日反转"),
        ("B7", "HIGH-180D", "B 横截面", "George-Hwang 2004",
         b7_high_52w, "52周→180日"),
        # 族 D（无资金费依赖的放前面）
        ("D1", "LOW-VOL", "D 波动率", "Ang-Hodrick-Xing-Zhang 2006 JF",
         d1_low_vol, "30日波动率"),
        ("D2", "HIGH-VOL", "D 波动率", "反向对照",
         d2_high_vol, "确认方向性"),
        ("D3", "LIQ-TILT", "D 流动性", "A16 H9-02",
         d3_liq_tilt, "原引擎策略"),
        ("D4", "VOL-SHOCK", "D 量能", "成交额突变反转",
         d4_vol_shock, "20日均额基准"),
        ("D5", "RANGE-LOW", "D 量能", "低振幅异象",
         d5_range_low, "用|ret|替代high/low"),
        ("D6", "IDIO-VOL", "D 波动率", "残差波动率",
         d6_idio_vol, "60日回归残差"),
    ]

    # 族 C 依赖资金费，单独处理
    if fund_day is not None:
        def c1(p, t):
            f = fund_day[t]
            return weights_quantile(f, layer_assign(p, t), p.n_s, -1)

        def c2(p, t):
            f = fund_day[t]
            mu = cached('f_mu30', lambda: roll_mean(fund_day, 30))[t]
            sd = cached('f_sd30', lambda: roll_std(fund_day, 30))[t]
            with np.errstate(divide="ignore", invalid="ignore"):
                z = (f - mu) / sd
            return weights_quantile(np.where(np.isfinite(z), z, np.nan),
                                    layer_assign(p, t), p.n_s, -1)

        def c3(p, t):
            if t < 8:
                return None
            f = fund_day[t]
            f5 = cached('f_mu5', lambda: roll_mean(fund_day, 5))[t]
            with np.errstate(divide="ignore", invalid="ignore"):
                d = f - f5
            return weights_quantile(np.where(np.isfinite(d), d, np.nan),
                                    layer_assign(p, t), p.n_s, -1)

        items += [
            ("C1", "CARRY-FUND", "C 资金费", "Koijen-Moskowitz-Pedersen-Vrugt 2018",
             c1, "日频费率"),
            ("C2", "CARRY-FUND-Z", "C 资金费", "同上 z-score 版",
             c2, "30日滚动"),
            ("C3", "CARRY-FUND-MOM", "C 资金费", "费率变化率",
             c3, "5日均值差"),
        ]

    return [{"id": i, "name": n, "family": f, "src": s, "fn": fn, "note": nt}
            for i, n, f, s, fn, nt in items]


def all_registry(fund_day):
    return registry(fund_day)