"""A17 · liq_tilt 的致命疑点：它是不是在偷偷做多"刚上市的新币"？

## 怀疑的链条

`liq_tilt` 的分层依据是 20 日均对数成交额。一个标的中位数以下就进低流动性层，
被**全额做多**。而新上市合约的成交额天然低——它刚上线，没有历史积累。

于是这条策略在无人察觉的情况下，变成了：
> **每天做多所有最近上市的合约，做空所有老的、大的合约。**

而加密市场有一个极强且**不可交易**的经验规律：新币上市首月往往暴涨
（上所效应 / listing pump）。如果你在它上市第一天就按"低流动性"逻辑
做多，你赚的是上币效应，不是流动性溢价。

这东西不可交易的三个理由：
1. 上市首日你未必抢得到货（流动性恰恰最差）
2. 涨完就砸，持有期不可控
3. 这个效应在 2021 年后已明显衰减，且高度依赖交易所上币政策

## 检验方法

对每个 t，记录低流动性层成员的"已上市天数"（从该标的第一天有价格算起）。
如果中位数远小于全样本中位数，说明分层在偷偷选新币。
再做一件事：**剔除上市不足 N 天的标的**，重算 liq_tilt 的 alpha。
若 alpha 大幅衰减 → 确认是上币效应，不是流动性溢价。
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


def listing_age(close):
    """每个标的在每个 t 的"已上市交易日数"，首日为 0。"""
    n_d, n_s = close.shape
    age = np.full((n_d, n_s), np.nan)
    first = np.full(n_s, -1)
    for j in range(n_s):
        v = np.where(np.isfinite(close[:, j]))[0]
        if v.size:
            first[j] = v[0]
    for t in range(n_d):
        m = (first >= 0) & (first <= t)
        age[t, m] = t - first[m]
    return age, first


def main():
    dates, syms, close, qv, adv, ret, n_d, n_s = load()
    age, first = listing_age(close)

    # 等权市场
    mkt = np.full(n_d, np.nan)
    for t in range(n_d):
        v = ret[t][np.isfinite(ret[t])]
        if v.size > 50:
            mkt[t] = v.mean()
    mkt_f = np.nan_to_num(mkt, nan=0.0)

    print("=" * 96)
    print("liq_tilt 是否在偷偷做多新币？   2020-01-01 .. 2026-10-31")
    print("=" * 96)

    # ---- 第一步：低流动性层的上市年龄 vs 全样本 ----
    ages_lo, ages_all = [], []
    for t in range(22, n_d - 1):
        ok = np.isfinite(adv[t]) & (qv[t] >= MIN_QV) & np.isfinite(ret[t + 1])
        idx = np.where(ok)[0]
        if idx.size < MIN_UNIVERSE:
            continue
        cuts = np.quantile(adv[t][idx], [1 / 3, 2 / 3])
        lay = np.digitize(adv[t][idx], cuts)
        lo = idx[lay == 0]
        a = age[t][ok]
        a = a[np.isfinite(a)]
        if lo.size >= MIN_LAYER and a.size:
            ages_lo.append(float(np.median(age[t][lo])))
            ages_all.append(float(np.median(a)))

    ages_lo = np.array(ages_lo)
    ages_all = np.array(ages_all)
    print(f"\n[分层年龄]  有效日数 {ages_lo.size}")
    print(f"  低流动性层成员 已上市天数中位数：{np.median(ages_lo):.0f} 日")
    print(f"  全样本成员     已上市天数中位数：{np.median(ages_all):.0f} 日")
    print(f"  比值 {np.median(ages_lo) / max(np.median(ages_all), 1):.2f}×")
    print(f"  低流动性层里上市不足 30 日的占比："
          f"{(ages_lo < 30).mean():.1%}（按日中位数计）")

    # ---- 第二步：剔除新币后重算 ----
    def run_liq(min_age: int, label: str):
        prev = np.zeros(n_s)
        gross = np.full(n_d, np.nan)
        turn = np.full(n_d, np.nan)
        for t in range(22, n_d - 1):
            ok = np.isfinite(adv[t]) & (qv[t] >= MIN_QV) & np.isfinite(ret[t + 1])
            if min_age > 0:
                ok = ok & np.isfinite(age[t]) & (age[t] >= min_age)
            idx = np.where(ok)[0]
            if idx.size < MIN_UNIVERSE:
                continue
            cuts = np.quantile(adv[t][idx], [1 / 3, 2 / 3])
            lay = np.digitize(adv[t][idx], cuts)
            lo, hi = idx[lay == 0], idx[lay == 2]
            if lo.size < MIN_LAYER or hi.size < MIN_LAYER:
                continue
            w = np.zeros(n_s)
            w[lo] += 1.0 / lo.size
            w[hi] -= 1.0 / hi.size
            gross[t] = float(np.nansum(w * ret[t + 1]))
            turn[t] = float(np.abs(w - prev).sum()) / 2.0
            prev = w
        m = np.isfinite(gross) & np.isfinite(turn)
        net = gross[m] - turn[m] * COST_ONE_WAY
        if net.size < 50:
            return None
        eq = np.cumprod(1 + net)
        ann = eq[-1] ** (365.0 / net.size) - 1
        mdd = float((eq / np.maximum.accumulate(eq) - 1).min())
        x = mkt_f[m]
        X = np.column_stack([np.ones(net.size), x])
        bh, *_ = np.linalg.lstsq(X, net, rcond=None)
        resid = net - X @ bh
        s2 = resid @ resid / (net.size - 2)
        cov = s2 * np.linalg.inv(X.T @ X)
        se = np.sqrt(np.diag(cov))
        return {"label": label, "n": int(net.size), "ann": float(ann),
                "mdd": float(mdd), "alpha_bp": float(bh[0] * 1e4),
                "alpha_t": float(bh[0] / se[0]), "beta": float(bh[1]),
                "net": net}

    rows = {}
    print(f"\n{'剔除条件':<22s} {'n':>5s} {'年化':>9s} {'MDD':>9s} {'alpha bp/日':>13s} {'t':>7s} {'beta':>7s}")
    print("-" * 96)
    for min_age in (0, 7, 30, 60, 90, 180, 365):
        r = run_liq(min_age, f"上市≥{min_age}日" if min_age else "全部（原版）")
        if r is None:
            print(f"{'上市≥' + str(min_age) + '日':<22s} 样本不足")
            continue
        rows[min_age] = r
        print(f"{r['label']:<22s} {r['n']:5d} {r['ann']:>+8.2%} {r['mdd']:>+8.2%} "
              f"{r['alpha_bp']:>+12.2f} {r['alpha_t']:>+7.2f} {r['beta']:>+7.3f}")

    base = rows[0]["alpha_bp"]
    print(f"\n相对原版的 alpha 衰减：")
    for k, r in rows.items():
        if k == 0:
            continue
        print(f"  剔除上市不足 {k:3d} 日  →  alpha {r['alpha_bp']:+.2f}bp  "
              f"({(r['alpha_bp'] / base - 1) * 100:+.1f}%)  t={r['alpha_t']:+.2f}")

    out = {"layer_age": {"lo_median": float(np.median(ages_lo)),
                         "all_median": float(np.median(ages_all))},
           "by_min_age": {str(k): {kk: vv for kk, vv in v.items() if kk != "net"}
                          for k, v in rows.items()}}
    with open(OUT / "A17_liq_listing_effect.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n→ {OUT / 'A17_liq_listing_effect.json'}")


if __name__ == "__main__":
    main()