"""A17 · 修正版安慰剂检验：控制换手后比较选股能力。

## 前一个版本为什么错

`run_20.py` 的 placebo 函数随机翻转多空符号，导致每期持仓几乎全换：
LIQ-TILT 真实换手 0.086，随机版 **1.045（12.1 倍）**。
成本拖累从 3.8%/年 飙到 45.8%/年，于是"随机版年化 −38.8%"。
这个数字衡量的是**交易成本**，不是选股能力。用它去和真实的 +43% 对比，
等于用"每天调仓的成本"击败"几乎不调仓的策略"，结论无效。

## 正确的检验：在毛收益层面比较，把成本单独隔离

三层设计：

1. **毛收益安慰剂**：完全不计成本，只比较 `w · ret` 的累乘。
   这才能回答"标签分配是否携带信息"。
2. **同换手洗牌**：不打乱符号，而是**打乱信号值在标的上的归属**
   （保持多空腿数、保持权重结构），这样换手率与真实版接近。
3. **时机置换**：把信号序列整体平移 K 天（K=1..20），破坏"信号与
   未来收益的同期对应"，但保留自相关结构与换手率。

## 判据

- 毛收益分位 > 95% 且 同换手洗牌分位 > 95% → 信号有真实选股能力
- 只有毛收益显著、同换手不显著 → 收益来自低换手，不是选股
- 两者都不显著 → 确实是噪声
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"

from replication_bench import (  # noqa: E402
    MIN_LEG, N_LAYERS, WARM, load_panel, metrics, split_windows,
)
import strategies_20 as S  # noqa: E402


def run_raw(p, fn, cost=0.0, shift: int = 0):
    """返回 (net 序列, mask)。shift>0 表示信号滞后 shift 天。"""
    n_d, n_s = p.n_d, p.n_s
    net = np.full(n_d, np.nan)
    turn = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    for t in range(WARM, n_d - 1):
        ts = t - shift
        if ts < WARM:
            continue
        w = fn(p, ts)
        if w is None:
            continue
        rn = np.nan_to_num(p.ret[t + 1], nan=0.0)
        net[t] = float(w @ rn) - float(np.abs(w - prev).sum()) / 2.0 * cost
        turn[t] = float(np.abs(w - prev).sum()) / 2.0
        prev = w
    m = np.isfinite(net)
    return net, m, turn


def annualize(net, m):
    r = net[m]
    if r.size < 100:
        return float("nan")
    eq = np.prod(1 + r)
    return float(eq ** (365.0 / r.size) - 1) if eq > 0 else -1.0


def shuffle_signal(p, item, n_iter=300, seed=11):
    """同换手洗牌：把信号的"标的归属"随机打乱，保留分位结构。

    做法：每期拿到信号向量，在可交易集合内随机置换信号值。
    这样层内排序结果变了（选股变了），但腿数、分层、权重量级不变。
    """
    rng = np.random.default_rng(seed)
    fn = item["fn"]

    real_net, real_m, real_turn = run_raw(p, fn, 0.0)
    real_ann = annualize(real_net, real_m)

    # 预先记录真实权重（用于复用结构）
    weights_path = {}
    for t in range(WARM, p.n_d - 1):
        w = fn(p, t)
        if w is not None:
            weights_path[t] = w

    anns = []
    turns = []
    for it in range(n_iter):
        def shuffled(pp, t, _r=rng, _wp=weights_path):
            w0 = _wp.get(t)
            if w0 is None:
                return None
            nz = np.where(w0 != 0)[0]
            if nz.size < 10:
                return w0
            mags = np.abs(w0[nz])
            signs = np.sign(w0[nz])
            perm = _r.permutation(nz.size)
            w2 = np.zeros_like(w0)
            w2[nz] = mags * signs[perm]
            return w2

        net, m, turn = run_raw(p, shuffled, 0.0)
        a = annualize(net, m)
        if np.isfinite(a):
            anns.append(a)
            turns.append(float(np.nanmean(turn[m])))

    anns = np.array(anns)
    if anns.size < 30:
        return {"status": "FAILED"}
    return {
        "status": "OK",
        "real_gross_ann": round(real_ann, 6),
        "real_turn": round(float(np.nanmean(real_turn[real_m])), 4),
        "placebo_median": round(float(np.median(anns)), 6),
        "placebo_p95": round(float(np.quantile(anns, 0.95)), 6),
        "placebo_max": round(float(anns.max()), 6),
        "percentile": round(float((anns < real_ann).mean()), 4),
        "placebo_turn": round(float(np.mean(turns)), 4) if turns else None,
        "n_iter": int(anns.size),
    }


def timing_placebo(p, item, shifts=range(1, 21)):
    """时机置换：信号整体滞后 K 天。保留自相关，破坏同期对应。"""
    fn = item["fn"]
    real_net, real_m, _ = run_raw(p, fn, 0.0)
    real_ann = annualize(real_net, real_m)
    anns = []
    for k in shifts:
        net, m, _ = run_raw(p, fn, 0.0, shift=k)
        a = annualize(net, m)
        if np.isfinite(a):
            anns.append(a)
    if not anns:
        return {"status": "FAILED"}
    anns = np.array(anns)
    return {"status": "OK", "real_gross_ann": round(real_ann, 6),
            "shifted_median": round(float(np.median(anns)), 6),
            "shifted_max": round(float(anns.max()), 6),
            "percentile": round(float((anns < real_ann).mean()), 4),
            "n_shift": int(anns.size)}


def main():
    p = load_panel()
    fund = np.load(SPRINT / "_tmp" / "funding_daily.npy")
    reg = S.registry(fund)

    # 只测全样本为正的两条 + 几个对照
    targets = ["D3", "A1", "A3", "A5", "C1", "A2"]
    print("=" * 108)
    print("修正版安慰剂：毛收益层面（不计成本），同换手洗牌 300 次")
    print("=" * 108)
    print(f"{'策略':<18s} {'真实毛年化':>10s} {'换手':>6s} {'洗牌中位':>10s} "
          f"{'洗牌p95':>10s} {'分位':>7s}")
    print("-" * 108)

    out = {}
    for tid in targets:
        item = next((x for x in reg if x["id"] == tid), None)
        if item is None:
            continue
        r = shuffle_signal(p, item, n_iter=300)
        out[tid] = {"name": item["name"], "shuffle": r}
        if r.get("status") == "OK":
            print(f"{item['id'] + ' ' + item['name']:<18s} "
                  f"{r['real_gross_ann']:>+9.2%} {r['real_turn']:>6.3f} "
                  f"{r['placebo_median']:>+9.2%} {r['placebo_p95']:>+9.2%} "
                  f"{r['percentile']:>6.1%}")
        else:
            print(f"{item['id'] + ' ' + item['name']:<18s} 失败")

    print("\n" + "=" * 108)
    print("时机置换：信号整体滞后 1~20 天（保留自相关，破坏同期对应）")
    print("=" * 108)
    print(f"{'策略':<18s} {'真实毛年化':>10s} {'滞后中位':>10s} {'滞后最大':>10s} {'分位':>7s}")
    print("-" * 108)
    for tid in targets:
        item = next((x for x in reg if x["id"] == tid), None)
        if item is None:
            continue
        r = timing_placebo(p, item)
        out[tid]["timing"] = r
        if r.get("status") == "OK":
            print(f"{item['id'] + ' ' + item['name']:<18s} "
                  f"{r['real_gross_ann']:>+9.2%} {r['shifted_median']:>+9.2%} "
                  f"{r['shifted_max']:>+9.2%} {r['percentile']:>6.1%}")

    with open(OUT / "A17_placebo_fixed.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n→ {OUT / 'A17_placebo_fixed.json'}")


if __name__ == "__main__":
    main()