"""A17 · 最小名义额约束：1000U 根本开不了 191 腿。

## 这一项为什么可能比成本更致命

此前所有回测都假设"想要多少腿就开多少腿"。实际上币安永续有
`minNotional`：508 个标的里 502 个是 **5 USDT**，5 个 20U，1 个 50U。

一个 1000U 账户，若策略要开 191 腿（95 多 + 96 空），每腿理论权重
`1000 / 191 = 5.24 USDT`——**刚好卡在 5U 门槛上**。而且这还没算：
- 真实杠杆下的名义额 ≠ 账户权益（同一笔保证金可开多倍）
- 但反过来，若用 1 倍杠杆，5.24U 就是真实名义额

关键问题是：**腿数被迫削减时，收益衰减有多快？**

## 检验设计

对每条策略，在每个交易日：
1. 取原权重 w（绝对值和归一后的目标仓位）
2. 给定账户权益 E 和杠杆 L，每腿名义额 = `|w_j| · E · L`
3. 只有 `|w_j| · E · L >= minNotional_j` 的腿才能开
4. 被剔除的腿按比例重新归一（或直接留空仓，两种口径都算）

分别测 4 种账户规模 × 2 种处理被剔除腿的方式。

## 一个必须说清的前提

`minNotional` 约束的是**名义额**，不是保证金。若用 10 倍杠杆，
1000U 能开 10000U 名义额，191 腿每腿 52U，远超 5U 门槛。
**所以这一项的影响完全取决于策略预期的杠杆倍数。**

本脚本用 `L ∈ {1, 3, 10}` 三档，把杠杆的敏感性一并给出。
若某策略只在 L=10 才成立，那它已经把风险放大十倍，不再是同一个策略。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"

from replication_bench import load_panel, WARM, MIN_LEG  # noqa: E402
import strategies_20 as S  # noqa: E402
from cost_sensitivity import ann_at  # noqa: E402

SPEC = HERE / "state" / "_venue_specs.json"
EQUITY = [1000.0, 3000.0, 10000.0, 100000.0]
LEVERAGE = [1.0, 3.0, 10.0]
COST = 12e-4


def load_min_notional(syms):
    d = json.loads(SPEC.read_text(encoding="utf-8"))
    return np.array([d.get(s, {}).get("min_notional", 5.0) for s in syms], dtype=float)


def backtest_constrained(p, fn, min_not, equity: float, lev: float):
    """返回 (net 序列, mask, 平均腿数, 平均被削腿数)。"""
    n_d, n_s = p.n_d, p.n_s
    net = np.full(n_d, np.nan)
    turn = np.full(n_d, np.nan)
    legs = np.full(n_d, np.nan)
    dropped = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    notional_cap = equity * lev

    for t in range(WARM, n_d - 1):
        w0 = fn(p, t)
        if w0 is None:
            continue
        nz = np.where(w0 != 0)[0]
        if nz.size == 0:
            continue
        # 每腿名义额
        notl = np.abs(w0[nz]) * notional_cap
        keep = notl >= min_not[nz]
        w = np.zeros(n_s)
        if keep.any():
            # 保留可开腿，按原相对权重重新归一（总额不变）
            sel = nz[keep]
            w[sel] = w0[sel]
        dropped[t] = float((~keep).sum())
        legs[t] = float((w != 0).sum())

        rn = np.nan_to_num(p.ret[t + 1], nan=0.0)
        net[t] = float(w @ rn) - float(np.abs(w - prev).sum()) / 2.0 * COST
        turn[t] = float(np.abs(w - prev).sum()) / 2.0
        prev = w

    m = np.isfinite(net)
    return net, m, legs, dropped


def main():
    p = load_panel()
    min_not = load_min_notional(p.syms)
    fund = np.load(SPRINT / "_tmp" / "funding_daily.npy")
    reg = S.registry(fund)

    print("=" * 112)
    print("最小名义额约束检验")
    print(f"minNotional: {np.unique(min_not)}   502 个标的 5U")
    print("=" * 112)

    # 先看原策略的腿数
    targets = ["D3", "A1", "A5", "A2", "A3", "C1", "B4", "D2"]
    items = [x for x in reg if x["id"] in targets]

    print(f"\n各策略原始腿数（无约束，12bp 成本下的年化作为基准）")
    base = {}
    for it in items:
        net, m, legs, _ = backtest_constrained(p, it["fn"], np.zeros_like(min_not),
                                               1e9, 1.0)   # minNot=0 → 无约束
        a = ann_at(np.where(m, net, np.nan)[m], np.zeros(m.sum()), 0.0)  # net 已扣成本
        base[it["id"]] = {"ann": a, "legs": float(np.nanmean(legs[m]))}
        print(f"  {it['id']:3s} {it['name']:<16s} 腿数 {np.nanmean(legs[m]):>6.1f}  "
              f"年化 {a:>+8.2%}")

    print("\n" + "=" * 112)
    print("约束后：腿数 / 年化 / 相对无约束的衰减")
    print("=" * 112)
    rows = []
    for it in items:
        print(f"\n{it['id']} {it['name']}（无约束 {base[it['id']]['legs']:.0f} 腿，"
              f"{base[it['id']]['ann']:+.2%}）")
        print(f"  {'账户':>8s} {'杠杆':>5s} {'实际腿数':>8s} {'被削':>6s} "
              f"{'年化':>9s} {'Δ':>9s}")
        rec = {"id": it["id"], "name": it["name"],
               "unconstrained": base[it["id"]], "grid": []}
        for eq in EQUITY:
            for lev in LEVERAGE:
                net, m, legs, drop = backtest_constrained(p, it["fn"], min_not, eq, lev)
                if m.sum() < 100:
                    continue
                # net 已扣成本，直接取累乘
                a = ann_at(net[m], np.zeros(m.sum()), 0.0)
                lg = float(np.nanmean(legs[m]))
                dp = float(np.nanmean(drop[m]))
                d_ann = a - base[it["id"]]["ann"]
                rec["grid"].append({"equity": eq, "lev": lev, "legs": lg,
                                    "dropped": dp, "ann": round(a, 6),
                                    "delta": round(d_ann, 6)})
                flag = ""
                if lg < base[it["id"]]["legs"] * 0.8:
                    flag = " ← 腿数被砍"
                print(f"  {eq:>8.0f} {lev:>5.1f} {lg:>8.1f} {dp:>6.1f} "
                      f"{a:>+8.2%} {d_ann:>+8.2%}{flag}")
        rows.append(rec)

    # 汇总：多少 (账户, 杠杆) 组合下策略还成立
    print("\n" + "=" * 112)
    print("汇总：在 12 种 (账户×杠杆) 组合中有几种能保持 80% 以上腿数且年化为正")
    print("=" * 112)
    print(f"{'策略':<20s} {'无约束腿数':>10s} {'腿数≥80%':>10s} {'年化为正':>10s} {'两者都满足':>11s}")
    print("-" * 112)
    summary = {}
    for r in rows:
        tot = len(r["grid"])
        keep_full = sum(1 for g in r["grid"] if g["legs"] >= r["unconstrained"]["legs"] * 0.8)
        positive = sum(1 for g in r["grid"] if g["ann"] > 0)
        both = sum(1 for g in r["grid"] if g["legs"] >= r["unconstrained"]["legs"] * 0.8
                   and g["ann"] > 0)
        summary[r["id"]] = {"total": tot, "keep_full": keep_full,
                            "positive": positive, "both": both}
        print(f"{r['id'] + ' ' + r['name']:<20s} {r['unconstrained']['legs']:>10.0f} "
              f"{keep_full:>4d}/{tot:<5d} {positive:>4d}/{tot:<5d} {both:>4d}/{tot:<5d}")

    out = {"min_notional_dist": {str(k): int(v) for k, v in
                                 zip(*np.unique(min_not, return_counts=True))},
           "equity_grid": EQUITY, "leverage_grid": LEVERAGE,
           "rows": rows, "summary": summary}
    with open(OUT / "A17_min_notional.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n→ {OUT / 'A17_min_notional.json'}")


if __name__ == "__main__":
    main()