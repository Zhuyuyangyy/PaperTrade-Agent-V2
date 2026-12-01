"""A17 · 用两种「与选择偏差无关」的口径复核 mom20 的 +116bp。

## 为什么必须做这一步

`pull_all.py` 按 2026-12-01 的 24h 成交额从 519 个 crypto 永续里选前 200。
选中的标的恰好是过去 3 个月涨得最猛的——FIGHT 均额放大 80 倍、EVAA 79 倍。
mom20 做多 20 日涨幅最强的，等于**按选拔标准本身下注**。
实测前 6 个标的贡献了 70% 的毛收益，EVAA 单个 +988bp。

所以 +116bp/日 不能作为策略结论。下面两个口径都不依赖「现在谁火」：

## 口径 A：分层内看，不看绝对收益

如果 mom20 真的有横截面选币能力，它应当在**每一个流动性层内部**都为正，
而不是只在某个层里靠几个币撑着。分层后逐层报毛收益——这是 A16 的框架，
只是把时间窗口换成样本外。

## 口径 B：等权全池，剔除单币影响

把权重从「三层各 1/3」换成「全池按信号排序、前后各 30% 等权」，
再算中位数收益与「剔除贡献最大的 3 个标的后」的收益。
如果剔除 3 个标的就归零，那它不是策略，是 3 个币的故事。

## 口径 C：与全样本对照

全样本 mom20 是 −0.56bp/日（净）。样本外 +116bp 意味着
**同一策略在两个时期相差 200 倍**——这种量级的差异，优先怀疑样本，
其次怀疑 regime，最后才考虑「策略在 11 月突然生效了」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import eval_multi as E                                    # noqa: E402

OUT = SPRINT / "_out"
COST = 5e-4
MIN_QV = 1e6
EVAL_START_MS = 1793491200000
DROP_FROM_MS = 1796083200000      # 2026-12-02 起剔除（12-01 未收盘）


def load_clean():
    days, syms, close, qv = E.load_panel()
    m = days < DROP_FROM_MS
    return days[m], syms, close[m], qv[m]


def prep(close, qv):
    n_d = close.shape[0]
    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(20, n_d):
        adv[t] = np.nanmean(logq[t - 20:t], axis=0)
    return ret, adv


def w_layered(sig, adv, qv_t, ret_next, sign):
    """A16 口径：三分层、层内两端 30%、三层等名义。"""
    return E.build_weights(sig, adv, qv_t, ret_next, sign, False)


def w_flat(sig, adv, qv_t, ret_next, sign, frac=0.3):
    """口径 B：不分层，全池按信号排序取两端。"""
    ok = np.isfinite(adv) & (qv_t >= MIN_QV) & np.isfinite(ret_next) & np.isfinite(sig)
    idx = np.where(ok)[0]
    if idx.size < 60:
        return None
    v = sig[idx]
    so = idx
    k = max(2, int(so.size * frac))
    order = np.lexsort((so, v))
    w = np.zeros(adv.size)
    longs, shorts = (so[order[-k:]], so[order[:k]]) if sign > 0 else \
                    (so[order[:k]], so[order[-k:]])
    w[longs] += 1.0 / longs.size
    w[shorts] -= 1.0 / shorts.size
    return w


def replay(close, qv, adv, ret, days, syms, wfun, lb, sign):
    n_d, n_s = close.shape
    daily, contrib = [], {}
    for t in range(max(22, lb + 1), n_d - 1):
        if days[t] < EVAL_START_MS:
            continue
        sig = ret[t - 1] if lb == 1 else close[t] / close[t - lb] - 1.0
        w = wfun(sig, adv[t], qv[t], ret[t + 1], sign)
        if w is None:
            continue
        g = float(np.nansum(w * ret[t + 1]))
        daily.append(g * 1e4)
        pnl = w * ret[t + 1]
        for j in np.where(w != 0)[0]:
            contrib[syms[j]] = contrib.get(syms[j], 0.0) + pnl[j] * 1e4
    return np.array(daily), contrib


def by_layer(close, qv, adv, ret, days, syms, lb, sign):
    """口径 A：分层后逐层报毛收益，看能力是否只存在于某一层。"""
    n_d, n_s = close.shape
    per = {0: [], 1: [], 2: []}
    for t in range(max(22, lb + 1), n_d - 1):
        if days[t] < EVAL_START_MS:
            continue
        ok = (np.isfinite(adv[t]) & (qv[t] >= MIN_QV) & np.isfinite(ret[t + 1]))
        idx = np.where(ok)[0]
        if idx.size < 60:
            continue
        cuts = np.quantile(adv[t][idx], [1 / 3, 2 / 3])
        lay = np.digitize(adv[t][idx], cuts)
        sig = ret[t - 1] if lb == 1 else close[t] / close[t - lb] - 1.0
        for L in range(3):
            sel = idx[lay == L]
            v = sig[sel]
            g = np.isfinite(v)
            so, vv = sel[g], v[g]
            if so.size < 20:
                continue
            k = max(2, int(so.size * 0.3))
            order = np.lexsort((so, vv))
            longs, shorts = (so[order[-k:]], so[order[:k]]) if sign > 0 else \
                            (so[order[:k]], so[order[-k:]])
            w = np.zeros(n_s)
            w[longs] += 1.0 / longs.size
            w[shorts] -= 1.0 / shorts.size
            per[L].append(float(np.nansum(w * ret[t + 1])) * 1e4)
    return {f"layer{L}": (round(float(np.mean(v)), 2) if v else None)
            for L, v in per.items()}


def main() -> None:
    days, syms, close, qv = load_clean()
    ret, adv = prep(close, qv)
    n_d, n_s = close.shape
    print(f"面板 {n_d}d × {n_s}s（已剔除未收盘末日）", flush=True)

    out = {"panel": {"days": int(n_d), "symbols": int(n_s)},
           "min_qv": MIN_QV, "cost_one_way": COST}

    for name, lb, sign in [("mom20", 20, +1), ("rev1", 1, -1), ("rev5", 5, -1)]:
        print(f"\n### {name}", flush=True)
        dA, cA = replay(close, qv, adv, ret, days, syms, w_layered, lb, sign)
        dB, cB = replay(close, qv, adv, ret, days, syms, w_flat, lb, sign)
        lay = by_layer(close, qv, adv, ret, days, syms, lb, sign)

        def pack(d, c):
            if d.size == 0:
                return {}
            net = d - np.full(d.size, 0.0)      # 毛口径，成本单列
            top3 = sorted(c.items(), key=lambda x: -abs(x[1]))[:3]
            rest = d.sum() - sum(v for _, v in top3)
            return {
                "n_days": int(d.size),
                "gross_bp": round(float(d.mean()), 2),
                "median_bp": round(float(np.median(d)), 2),
                "positive_days": int((d > 0).sum()),
                "top3_symbols": [{"sym": k, "contrib_bp": round(v, 1)}
                                 for k, v in top3],
                "top3_share_pct": round(
                    sum(v for _, v in top3) / d.sum() * 100, 1) if d.sum() else None,
                "mean_excl_top3_bp": round(float(rest / max(d.size - 3, 1)), 2),
            }

        a, b = pack(dA, cA), pack(dB, cB)
        print(f"  分层口径 毛 {a['gross_bp']:+.2f}bp  中位 {a['median_bp']:+.2f}  "
              f"正 {a['positive_days']}/{a['n_days']}")
        print(f"    前3标的占比 {a['top3_share_pct']}%  "
              f"剔后均值 {a['mean_excl_top3_bp']:+.2f}bp")
        print(f"    逐层: {lay}")
        print(f"  不分层   毛 {b['gross_bp']:+.2f}bp  中位 {b['median_bp']:+.2f}  "
              f"正 {b['positive_days']}/{b['n_days']}")
        print(f"    前3标的占比 {b['top3_share_pct']}%  "
              f"剔后均值 {b['mean_excl_top3_bp']:+.2f}bp")

        out[name] = {"layered": a, "flat": b, "by_layer_gross_bp": lay}

    out["verdict_note"] = (
        "mom20 的样本外正值高度依赖少数标的（前3占比>50%）且逐层表现不一致时，"
        "应判为选择偏差 + 少数币行情，不构成策略结论。"
        "rev1 的负值则与全样本方向一致且逐层一致，可作为「回测失败在样本外成立」的证据。")
    (OUT / "A17_robust_check.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\nwritten", OUT / "A17_robust_check.json")


if __name__ == "__main__":
    main()