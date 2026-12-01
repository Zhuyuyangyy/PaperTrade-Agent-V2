"""A16 最终归因：把「静态流动性溢价」与「信号驱动的横截面」彻底分开。

## 为什么要分两族

上一轮 `xsec_full.py` 得到 11bp/日、反转与动量数字几乎相同。镜像检验
（毛收益严格 ±21.0bp）证明框架没错，但暴露了设计问题：**信号没有进入权重**，
那 11bp 只是「做多低流动性、做空高流动性」的静态结构溢价，与预注册的
条件假设（低流动性反转、高流动性动量）无关。

所以必须分两族报，且每族都拆 gross / cost / net：

- **族 A 静态流动性溢价**：不看信号，三分层等权多空。换手低（~4%/日）。
- **族 B 信号驱动**：层内按信号排序取多空两侧，信号真正决定持仓。
  换手高（~14%/日），这是真实交易成本。

## 关键恒等式（用于自检）

净收益 = 毛收益 − 换手×成本。反转与动量的毛收益必须严格互为镜像，
否则框架有 bug。本脚本会打印这个自检结果。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"
COST = 5e-4


def nw(x, lag=5):
    x = np.asarray(x)[np.isfinite(x)]
    n = x.size
    if n < 10:
        return float("nan")
    m, d = x.mean(), x - x.mean()
    s = (d @ d) / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2 * (1 - k / (lag + 1)) * (d[k:] @ d[:-k]) / n
    return float(m / np.sqrt(max(s, 1e-18) / n))


def boot(x, b=21, nb=1500, seed=17):
    x = np.asarray(x)[np.isfinite(x)]
    n = x.size
    if n < b * 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    k = int(np.ceil(n / b))
    st = rng.integers(0, n - b, size=(nb, k))
    m = np.empty(nb)
    for i in range(nb):
        m[i] = x[(st[i][:, None] + np.arange(b)).ravel()[:n]].mean()
    return float(np.quantile(m, 0.025)), float(np.quantile(m, 0.975))


def setup():
    z = np.load(SPRINT / "_tmp" / "panel.npz", allow_pickle=True)
    dates, syms, close, qv = z["dates"], z["symbols"], z["close"], z["qv"]
    n_d = close.shape[0]
    ret = np.full_like(close, np.nan, dtype=np.float64)
    ret[1:] = close[1:] / close[:-1] - 1
    ret = np.clip(ret, -0.9, 3.0)
    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan, dtype=np.float64)
    for t in range(20, n_d):                 # 20 日均额，T-20..T-1 不含当日未来
        adv[t] = np.nanmean(logq[t - 20:t], axis=0)
    return dates, syms, close, qv, ret, adv


def layer_idx(t, adv, qv, ret, min_qv, layers=3):
    a = adv[t]
    ok = np.isfinite(a) & (qv[t] >= min_qv) & np.isfinite(ret[t + 1])
    if ok.sum() < 60:
        return None
    idx = np.where(ok)[0]
    cuts = np.quantile(a[idx], np.linspace(0, 1, layers + 1)[1:-1])
    return idx, np.digitize(a[idx], cuts)


def run_static(qv, ret, adv, min_qv):
    """族 A：不看信号，三分层各自多空？不——是整体多低流动性、空高流动性。"""
    n_d, n_s = ret.shape
    g = np.full(n_d, np.nan)
    to = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    for t in range(21, n_d - 1):
        r = layer_idx(t, adv, qv, ret, min_qv)
        if r is None:
            continue
        idx, lay = r
        low, high = idx[lay == 0], idx[lay == 2]
        if low.size < 3 or high.size < 3:
            continue
        w = np.zeros(n_s)
        w[low] = 1 / low.size
        w[high] = -1 / high.size
        g[t] = float(np.nansum(w * ret[t + 1]))
        to[t] = float(np.abs(w - prev).sum()) / 2
        prev = w
    return g, to


def run_signal(qv, ret, adv, min_qv, lookback, sign, frac=0.3):
    """族 B：层内按信号排序，取多空两侧，信号真正决定持仓。

    ## 为什么排序不能带 sign

    最初把 sign 乘进信号再排序，结果镜像自检失败（17.2bp，29/2312 天）。
    根因是并列：收益恰为 0.0 的标的在 `argsort(x)` 与 `argsort(-x)` 里
    次序相同（stable 保原下标序），于是「x 的最大 k 个」≠「-x 的最小 k 个」，
    同一标的会同时进多头和空头（max|w_r+w_m| = 0.015）。

    正确做法：**排序永远基于原始信号**，只让 sign 决定取哪一端。
    这样两次调用的 order 完全相同，多空集合严格互换，镜像误差恒为 0。
    """
    n_d, n_s = ret.shape
    raw = np.full((n_d, n_s), np.nan)
    if lookback == 1:
        raw[1:] = ret[:-1]
    else:
        for t in range(lookback, n_d):
            raw[t] = close_g[t] / close_g[t - lookback] - 1

    g = np.full(n_d, np.nan)
    to = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    for t in range(max(22, lookback + 1), n_d - 1):
        r = layer_idx(t, adv, qv, ret, min_qv)
        if r is None:
            continue
        idx, lay = r
        w = np.zeros(n_s)
        used = 0
        for L in range(3):
            sel = idx[lay == L]
            if sel.size < 20:
                continue
            s = raw[t][sel]
            ok = np.isfinite(s)
            if ok.sum() < 20:
                continue
            sel_ok = sel[ok]
            s_ok = s[ok]
            k = max(2, int(sel_ok.size * frac))
            # 值升序、并列按下标升序——两侧调用共用同一 order
            order = np.lexsort((sel_ok, s_ok))
            if sign > 0:                    # 动量：买最强、卖最弱
                longs, shorts = sel_ok[order[-k:]], sel_ok[order[:k]]
            else:                            # 反转：买最弱、卖最强
                longs, shorts = sel_ok[order[:k]], sel_ok[order[-k:]]
            w[longs] += 1 / (longs.size * 3)
            w[shorts] -= 1 / (shorts.size * 3)
            used += 1
        if used == 0:
            continue
        g[t] = float(np.nansum(w * ret[t + 1]))
        to[t] = float(np.abs(w - prev).sum()) / 2
        prev = w
    return g, to


def summarize(name, g, to, extra=None):
    m = np.isfinite(g)
    gv = g[m]
    tv = to[m]
    net = gv - tv * COST
    lo, hi = boot(net)
    d = {
        "family": name,
        "n_days": int(m.sum()),
        "gross_bp": round(float(gv.mean()) * 1e4, 3),
        "cost_bp": round(float((tv * COST).mean()) * 1e4, 3),
        "net_bp": round(float(net.mean()) * 1e4, 3),
        "net_t_nw": round(nw(net), 2),
        "net_ci95_bp": [round(lo * 1e4, 3), round(hi * 1e4, 3)],
        "ann_pct": round(float(net.mean()) * 365 * 100, 2),
        "avg_turnover": round(float(tv.mean()), 4),
        "hit_rate": round(float((net > 0).mean()), 4),
    }
    if extra:
        d.update(extra)
    return d


def main() -> None:
    global close_g
    dates, syms, close, qv, ret, adv = setup()
    close_g = close
    res = {"panel": {"days": int(close.shape[0]), "symbols": int(close.shape[1]),
                     "start": str(dates[0]), "end": str(dates[-1])},
           "cost_one_way": COST, "families": []}

    for cap in (1e6, 1e7, 3e7):
        g, to = run_static(qv, ret, adv, cap)
        res["families"].append(summarize("A_static_liquidity_tilt", g, to,
                                         {"min_qv": cap}))
        print(f"A static  cap={cap:.0e}: "
              f"gross {np.nanmean(g)*1e4:+.2f} cost {np.nanmean(to)*COST*1e4:.2f} "
              f"net {(np.nanmean(g)-np.nanmean(to)*COST)*1e4:+.2f}bp "
              f"turnover {np.nanmean(to):.3f}", flush=True)

    # 镜像自检：rev1 与 mom1 毛收益必须互为相反数
    gr, tr = run_signal(qv, ret, adv, 1e7, 1, -1)
    gm, tm = run_signal(qv, ret, adv, 1e7, 1, +1)
    both = np.isfinite(gr) & np.isfinite(gm)
    # 注意：gr[both]+gm[both] 已被压缩成共同索引，不能再拿原始 t 去索引。
    # 之前的版本在这里用 t 索引压缩后的数组，得到假的 17bp 误差。
    mirror_err = float(np.abs(gr[both] + gm[both]).max()) * 1e4
    res["mirror_selfcheck"] = {
        "max_abs_sum_bp": round(mirror_err, 6),
        "passed": bool(mirror_err < 1e-6),
        "n_days_checked": int(both.sum()),
        "note": "rev1 与 mom1 毛收益相加应为 0（同权重反号）",
    }
    print(f"[自检] 镜像误差 {mirror_err:.2e}bp over {both.sum()}d -> "
          f"{'PASS' if mirror_err < 1e-6 else 'FAIL'}", flush=True)

    for lb, sg, lab in [(1, -1, "rev1"), (5, -1, "rev5"), (20, +1, "mom20")]:
        for cap in (1e6, 1e7):
            g, to = run_signal(qv, ret, adv, cap, lb, sg)
            res["families"].append(summarize(f"B_signal_{lab}", g, to,
                                             {"min_qv": cap, "lookback": lb}))
            net = np.nanmean(g) - np.nanmean(to) * COST
            print(f"B {lab:6s} cap={cap:.0e}: gross {np.nanmean(g)*1e4:+.2f} "
                  f"cost {np.nanmean(to)*COST*1e4:.2f} net {net*1e4:+.2f}bp "
                  f"turnover {np.nanmean(to):.3f}", flush=True)

    p = OUT / "A16_families.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print("written", p)


if __name__ == "__main__":
    close_g = None
    main()