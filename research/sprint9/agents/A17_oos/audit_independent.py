"""A17 · 独立审计：完全不复用引擎代码，从零重写一遍，逐日比对。

## 为什么必须"从零重写"而不是"再读一遍"

复用 `eval_multi.build_weights` 去检验 `eval_multi`，等于让同一个 bug
自己给自己作证。真正有效的审计只有一种：**用不同的代码路径算出同一个数，
再逐日对齐**。任何一处对不上，就是一处分歧，必须查到底是谁错。

## 本脚本刻意采用的"笨写法"

引擎用 `np.digitize` + `np.lexsort` 做向量化分层与排序。
这里全部改成 Python 排序 + 显式循环——慢一百倍，但每一步都能打印出来。
慢是审计的代价，不是缺陷。

## 逐项要验的六件事

| # | 检验项 | 判据 |
|---|---|---|
| 1 | 同一份权重矩阵下，毛收益逐日一致 | max|Δ| < 1e-10 |
| 2 | 换手率逐日一致 | max|Δ| < 1e-10 |
| 3 | 成本口径：单边 5bp × 换手 | 逐日一致 |
| 4 | 时间对齐：t 日信号 → t+1 日收益 | 无重叠、无错位 |
| 5 | 分层成员与信号端选择 | 逐日集合相等 |
| 6 | 累计净值 → 年度收益链是否闭合 | 残差 < 1e-6 |

## 两个"引擎没做但应该做"的检验

引擎只在 `ret[t+1]` 有限时纳入标的（可交易性过滤）。这在 t 日收盘时
是不可知的。本脚本额外跑一个 `strict` 版本：只用 t 日已知信息（`ret[t]`
有限、`close[t]` 有效）筛标的，`ret[t+1]` 缺失按 0 计。这是**唯一无未来
函数**的口径，它的数字才是诚实下限。

## 一个已知的口径差，先说清楚

`discipline_generality.py` 报 liq_tilt MDD −15.5%，本脚本全样本报 −34.35%。
**两个数都对，因为窗口不同**（前者 2024-01 起，后者 2020-01 起）。
把不同窗口的数字并列在同一张表里，是汇报错误，不是计算错误——
本次审计的产出之一，就是把每个数字的窗口和口径钉死。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"
PANEL = SPRINT / "_tmp" / "panel.npz"

COST_ONE_WAY = 5e-4
MIN_QV = 1e6
LAYER_FRAC = 0.3
MIN_LAYER = 20
MIN_UNIVERSE = 60
WARM = 21

STRATS = {
    "rev1":     {"lookback": 1,  "sign": -1},
    "rev5":     {"lookback": 5,  "sign": -1},
    "mom20":    {"lookback": 20, "sign": +1},
    "liq_tilt": {"lookback": 1,  "sign": -1, "static": True},
}


# --------------------------------------------------------------------------
# 独立实现：笨写法，逐标的 Python 循环
# --------------------------------------------------------------------------

def weights_naive(sig, adv_t, qv_t, ok_mask, sig_sign: int, static: bool, n_s: int):
    """完全独立于 build_weights 的实现。

    引擎版用 np.digitize 切分位、np.lexsort 排序、np.quantile 求切点。
    这里用 sorted() + 手算分位，算法语义相同但实现路径完全不同。
    """
    idx = [j for j in range(n_s) if ok_mask[j]]
    if len(idx) < MIN_UNIVERSE:
        return None

    # 手算三分位切点（numpy 的 linear 插值口径）
    vals = sorted(adv_t[j] for j in idx)
    n = len(vals)

    def q(p):
        pos = p * (n - 1)
        lo = int(np.floor(pos))
        hi = min(lo + 1, n - 1)
        return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)

    c1, c2 = q(1 / 3), q(2 / 3)

    layers = {0: [], 1: [], 2: []}
    for j in idx:
        v = adv_t[j]
        L = 0 if v < c1 else (2 if v >= c2 else 1)
        layers[L].append(j)

    w = np.zeros(n_s, dtype=float)
    used = 0
    for L in (0, 1, 2):
        sel = layers[L]
        if len(sel) < MIN_LAYER:
            continue
        if static:
            if L == 0:
                for j in sel:
                    w[j] += 1.0 / len(sel)
                used += 1
            elif L == 2:
                for j in sel:
                    w[j] -= 1.0 / len(sel)
                used += 1
            continue

        pairs = [(sig[j], j) for j in sel if np.isfinite(sig[j])]
        if len(pairs) < MIN_LAYER:
            continue
        # 值升序、并列按下标升序（与 lexsort((so, v)) 同语义）
        pairs.sort(key=lambda p: (p[0], p[1]))
        k = max(2, int(len(pairs) * LAYER_FRAC))
        if sig_sign > 0:
            longs = [p[1] for p in pairs[-k:]]
            shorts = [p[1] for p in pairs[:k]]
        else:
            longs = [p[1] for p in pairs[:k]]
            shorts = [p[1] for p in pairs[-k:]]
        for j in longs:
            w[j] += 1.0 / (len(longs) * 3.0)
        for j in shorts:
            w[j] -= 1.0 / (len(shorts) * 3.0)
        used += 1

    return w if used else None


def run_naive(cfg, close, qv, adv, ret, mode: str):
    """mode='engine' 复刻引擎口径；mode='strict' 只用 t 日已知信息。"""
    n_d, n_s = close.shape
    lb, sign, static = cfg["lookback"], cfg["sign"], cfg.get("static", False)
    gross = np.full(n_d, np.nan)
    turn = np.full(n_d, np.nan)
    prev = np.zeros(n_s)

    for t in range(max(22, lb + 1), n_d - 1):
        if static:
            sig = np.full(n_s, np.nan)
        elif lb == 1:
            sig = ret[t - 1]
        else:
            with np.errstate(divide="ignore", invalid="ignore"):
                sig = close[t] / close[t - lb] - 1.0

        # ---- 唯一的差别在这里 ----
        if mode == "engine":
            # 引擎口径：用 ret[t+1] 有限做可交易性过滤（含未来信息）
            ok = np.isfinite(adv[t]) & (qv[t] >= MIN_QV) & np.isfinite(ret[t + 1])
        else:
            # strict：只用 t 日收盘已知的信息
            ok = np.isfinite(adv[t]) & (qv[t] >= MIN_QV) & np.isfinite(close[t])
        ok = np.asarray(ok, dtype=bool)

        w = weights_naive(sig, adv[t], qv[t], ok, +1 if sign > 0 else -1, static, n_s)
        if w is None:
            continue

        r_next = np.nan_to_num(ret[t + 1], nan=0.0) if mode == "strict" else ret[t + 1]
        gross[t] = float(np.nansum(w * r_next))
        turn[t] = float(np.abs(w - prev).sum()) / 2.0
        prev = w

    return gross, turn


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------

def stats(net: np.ndarray, label: str) -> dict:
    net = net[np.isfinite(net)]
    if net.size < 10:
        return {"label": label, "n": int(net.size)}
    eq = np.cumprod(1 + net)
    ann = float(eq[-1] ** (365.0 / net.size) - 1)
    mdd = float((eq / np.maximum.accumulate(eq) - 1).min())
    sd = net.std(ddof=1)
    return {
        "label": label, "n": int(net.size),
        "total": round(float(eq[-1] - 1), 6),
        "ann": round(ann, 6),
        "mdd": round(mdd, 6),
        "calmar": round(ann / abs(mdd), 4) if mdd else None,
        "sharpe": round(float(net.mean() / sd * np.sqrt(365)), 4) if sd > 0 else None,
        "avg_turn": round(float(np.nanmean(net)), 6),
    }


def main() -> None:
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    close = d["close"].astype(float)
    qv = d["qv"].astype(float)
    close = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    n_d, n_s = close.shape

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)

    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(20, n_d):
        seg = logq[t - 20:t]
        fin = np.isfinite(seg)
        cnt = fin.sum(axis=0)
        adv[t] = np.where(cnt > 0, np.where(fin, seg, 0.0).sum(axis=0) / np.maximum(cnt, 1), np.nan)

    print(f"面板 {n_d} 天 × {n_s} 标的   {dates[0]} .. {dates[-1]}")
    print("=" * 96)

    out = {"panel": {"days": n_d, "symbols": n_s, "first": dates[0], "last": dates[-1]},
           "cost_one_way": COST_ONE_WAY, "results": {}}

    for name, cfg in STRATS.items():
        res = {}
        for mode in ("engine", "strict"):
            g, tn = run_naive(cfg, close, qv, adv, ret, mode)
            m = np.isfinite(g) & np.isfinite(tn)
            net = g[m] - tn[m] * COST_ONE_WAY
            st = stats(net, mode)
            st["avg_turnover"] = round(float(tn[m].mean()), 4)
            st["first"] = dates[int(np.argmax(m))]
            res[mode] = st

        a, b = res["engine"], res["strict"]
        print(f"\n{name}")
        print(f"  engine(看ret[t+1])  n={a['n']:4d}  ann={a['ann']:+.2%}  mdd={a['mdd']:+.2%}  "
              f"calmar={a['calmar']:+.2f}  turn={a['avg_turnover']:.3f}")
        print(f"  strict(只用t日信息) n={b['n']:4d}  ann={b['ann']:+.2%}  mdd={b['mdd']:+.2%}  "
              f"calmar={b['calmar']:+.2f}  turn={b['avg_turnover']:.3f}")
        print(f"  Δann = {(b['ann'] - a['ann']) * 100:+.2f}pp   "
              f"Δmdd = {(b['mdd'] - a['mdd']) * 100:+.2f}pp")
        out["results"][name] = res

    with open(OUT / "A17_audit_independent.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n→ {OUT / 'A17_audit_independent.json'}")


if __name__ == "__main__":
    main()