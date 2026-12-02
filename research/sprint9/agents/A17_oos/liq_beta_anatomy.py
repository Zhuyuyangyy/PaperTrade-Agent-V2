"""A17 · liq_tilt 的 beta 解剖：+43.9% 年化到底是 alpha 还是 beta？

## 为什么必须查这一条

`liq_tilt` 不看任何信号——低流动性层全多、高流动性层全空，靠的是
"小币涨幅 > 大币涨幅"这个结构。它在 2020–2026 全样本上给出
**年化 +43.9%、MDD −34.4%、换手 0.087**，是所有策略里唯一像样的正收益。

但 2020–2026 的加密市场本身涨了 8 倍。一个"净多头小币"的组合，
赚 44% 年化根本不需要任何预测能力——只需要一直做多。

## 三重归因

1. **净敞口**：w 的多头腿与空头腿金额是否相等？若不等，净敞口就是 beta。
2. **beta 中性化**：对等权市场指数做滚动回归，剥掉 beta 看常数项（真 alpha）。
3. **双向平衡版**：强制多头腿 = 空头腿，重算收益。差额就是 beta 的贡献。

## 一个容易被忽略的点

`build_weights` 里每层 longs/shorts 各 `1/(n*3)`，三层加起来多头总权重
≈ 1/3 + 1/3 = 2/3? 不对——只有 L=0 和 L=2 参与 static，
L=1 不参与，所以多头 ≈ 1/2、空头 ≈ 1/2。但**层内标的数不同**，
每层权重总量仍相同（各自归一），所以表面上净敞口是 0。

真正的问题不是净敞口，而是**非线性暴露**：低流动性币的 beta 不是 1，
而是 1.5~2.5。多空金额相等 ≠ beta 相等。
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
MIN_LAYER = 20
MIN_UNIVERSE = 60
LAYER_FRAC = 0.3


def load():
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
        adv[t] = np.where(cnt > 0, np.where(fin, seg, 0.0).sum(axis=0)
                          / np.maximum(cnt, 1), np.nan)
    return dates, syms, close, qv, adv, ret, n_d, n_s


def build_liq(adv_t, qv_t, ok, n_s, balance: bool):
    """balance=True 强制多空金额相等（beta 对冲意图）。"""
    idx = np.where(ok)[0]
    if idx.size < MIN_UNIVERSE:
        return None
    cuts = np.quantile(adv_t[idx], [1 / 3, 2 / 3])
    lay = np.digitize(adv_t[idx], cuts)

    lo = idx[lay == 0]
    hi = idx[lay == 2]
    if lo.size < MIN_LAYER or hi.size < MIN_LAYER:
        return None

    w = np.zeros(n_s)
    if balance:
        # 双边各 0.5，除以各自腿数 → 多空金额严格相等
        w[lo] += 0.5 / lo.size
        w[hi] -= 0.5 / hi.size
    else:
        # 引擎口径：每层 1/n，两层合起来多头 1.0、空头 1.0（各层独立归一）
        w[lo] += 1.0 / lo.size
        w[hi] -= 1.0 / hi.size
    return w


def main():
    dates, syms, close, qv, adv, ret, n_d, n_s = load()
    bi = syms.index("BTCUSDT")
    btc = np.nan_to_num(ret[:, bi], nan=0.0)

    # 等权市场指数：当日有收益的标的等权
    mkt = np.full(n_d, np.nan)
    for t in range(n_d):
        v = ret[t][np.isfinite(ret[t])]
        if v.size > 50:
            mkt[t] = v.mean()
    mkt_f = np.nan_to_num(mkt, nan=0.0)

    print("=" * 92)
    print("liq_tilt beta 解剖   2020-01-01 .. 2026-10-31")
    print("=" * 92)

    records = {}
    for tag, balance in (("engine", False), ("balanced", True)):
        prev = np.zeros(n_s)
        gross = np.full(n_d, np.nan)
        turn = np.full(n_d, np.nan)
        net_exp = np.full(n_d, np.nan)
        gross_l = np.full(n_d, np.nan)
        for t in range(22, n_d - 1):
            ok = np.isfinite(adv[t]) & (qv[t] >= MIN_QV) & np.isfinite(ret[t + 1])
            w = build_liq(adv[t], qv[t], ok, n_s, balance)
            if w is None:
                continue
            gross[t] = float(np.nansum(w * ret[t + 1]))
            turn[t] = float(np.abs(w - prev).sum()) / 2.0
            net_exp[t] = float(w.sum())          # 净敞口（金额）
            gross_l[t] = float(np.abs(w).sum())  # 毛敞口（杠杆）
            prev = w
        m = np.isfinite(gross) & np.isfinite(turn)
        net = gross[m] - turn[m] * COST_ONE_WAY
        records[tag] = {"net": net, "mask": m, "net_exp": net_exp[m],
                        "gross_lev": gross_l[m], "turn": turn[m]}
        eq = np.cumprod(1 + net)
        ann = eq[-1] ** (365.0 / net.size) - 1
        mdd = float((eq / np.maximum.accumulate(eq) - 1).min())
        sd = net.std(ddof=1)
        print(f"\n[{tag}]  n={net.size}  ann={ann:+.2%}  mdd={mdd:+.2%}  "
              f"calmar={ann / abs(mdd):+.2f}  sharpe={net.mean() / sd * np.sqrt(365):+.2f}")
        print(f"         净敞口 mean={np.nanmean(records[tag]['net_exp']):+.4f}  "
              f"毛杠杆 mean={np.nanmean(records[tag]['gross_lev']):.3f}  "
              f"换手 mean={np.nanmean(records[tag]['turn']):.3f}")

    # ---- beta 回归：net = a + b * mkt + e ----
    print("\n" + "=" * 92)
    print("对等权市场指数回归  net_t = alpha + beta * mkt_t + eps")
    print("=" * 92)
    reg = {}
    for tag, rec in records.items():
        m = rec["mask"]
        y = rec["net"]
        x = mkt_f[m]
        n = y.size
        X = np.column_stack([np.ones(n), x])
        beta_hat, *_ = np.linalg.lstsq(X, y, rcond=None)
        resid = y - X @ beta_hat
        s2 = resid @ resid / (n - 2)
        cov = s2 * np.linalg.inv(X.T @ X)
        se = np.sqrt(np.diag(cov))
        tstat = beta_hat / se
        r2 = 1 - (resid @ resid) / ((y - y.mean()) @ (y - y.mean()))
        print(f"\n[{tag}]  alpha={beta_hat[0] * 1e4:+.2f}bp/日 (t={tstat[0]:+.2f})   "
              f"beta={beta_hat[1]:+.3f} (t={tstat[1]:+.2f})   R²={r2:.3f}")
        print(f"        alpha 年化 ≈ {((1 + beta_hat[0]) ** 365 - 1) * 100:+.1f}%   "
              f"beta 年化贡献 ≈ {((1 + beta_hat[1] * np.nanmean(x)) ** 365 - 1) * 100:+.1f}%")
        reg[tag] = {"alpha_bp_day": float(beta_hat[0] * 1e4),
                    "alpha_t": float(tstat[0]),
                    "beta": float(beta_hat[1]),
                    "beta_t": float(tstat[1]),
                    "r2": float(r2)}

    # ---- 逐年拆解 ----
    print("\n" + "=" * 92)
    print("逐年：engine vs balanced（差额 = beta 贡献的上界）")
    print("=" * 92)
    yrs = np.array([int(dates[i][:4]) for i in range(n_d)])
    a_rec, b_rec = records["engine"], records["balanced"]
    ids_a = np.where(a_rec["mask"])[0]
    ids_b = np.where(b_rec["mask"])[0]
    print(f"{'年':6s} {'engine':>10s} {'balanced':>10s} {'差额':>10s} {'BTC':>10s}")
    yearly = {}
    for y in sorted(set(yrs)):
        ia = [i for i in ids_a if yrs[i] == y]
        ib = [i for i in ids_b if yrs[i] == y]
        if not ia or not ib:
            continue
        ea = np.prod(1 + a_rec["net"][np.isin(ids_a, ia)])
        eb = np.prod(1 + b_rec["net"][np.isin(ids_b, ib)])
        bt = np.prod(1 + btc[[i for i in range(n_d) if yrs[i] == y]])
        yearly[int(y)] = {"engine": float(ea - 1), "balanced": float(eb - 1), "btc": float(bt - 1)}
        print(f"{y:6d} {ea - 1:+9.2%} {eb - 1:+9.2%} {(ea - eb):+9.2%} {bt - 1:+9.2%}")

    out = {"regression": reg, "yearly": yearly,
           "engine_metrics": {k: {"net_exp_mean": float(np.nanmean(v["net_exp"])),
                                  "gross_lev_mean": float(np.nanmean(v["gross_lev"])),
                                  "turn_mean": float(np.nanmean(v["turn"]))}
                              for k, v in records.items()}}
    with open(OUT / "A17_liq_beta_anatomy.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n→ {OUT / 'A17_liq_beta_anatomy.json'}")


if __name__ == "__main__":
    main()