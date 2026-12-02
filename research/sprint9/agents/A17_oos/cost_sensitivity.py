"""A17 · 成本敏感性矩阵与 breakeven cost。

## 为什么这一步比再试十条策略更有价值

上一轮已经确认：21 条策略里 0 条过 DSR。但 DSR 用的是 12bp 成本假设。
问题在于——**12bp 是我拍的，不是市场给的**。真实成本取决于：
- taker 还是 maker（4bp vs 2bp，甚至返佣）
- 标的流动性（主流币 1bp 滑点，长尾币 20bp 都不够）
- 下单规模（1000U 和 1M U 完全两回事）

所以真正该问的不是"12bp 下活不活"，而是：
> **这条策略的 breakeven 成本是多少？现实成本能落在它左边吗？**

## breakeven 的解析解法

净收益 `net_t = gross_t - turn_t · c`。
年化 `ann(c) = [∏(1 + gross_t - turn_t·c)]^(365/n) - 1`。

`ann(c)` 对 c 单调递减（turn ≥ 0），所以二分 30 次就能定到 1e-10。
不用重跑回测，不用网格扫描。

## 三档现实成本锚点（2026-12 币安 USDT 永续，VIP0）

| 档位 | 构成 | 单边 |
|---|---|---|
| maker 返佣 | -1bp（做市商返佣）+ 1bp 滑点 | **0 bp** |
| maker 普通 | 2bp + 1bp 滑点 | **3 bp** |
| taker 主流币 | 4bp + 1bp 滑点 | **5 bp** |
| taker 长尾币 | 4bp + 8bp 滑点 | **12 bp** ← 上轮假设 |
| taker 极端 | 4bp + 21bp 滑点 | **25 bp** |

## 一个必须提前说清的局限

低换手策略能扛高成本，**但低换手不等于低风险**。D3 LIQ-TILT 换手 0.086，
25bp 下仍有正收益，可它的腿分解显示是 short vol on small caps——
能扛成本，不代表值得做。成本韧性只回答"能不能活"，不回答"该不该做"。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"

from replication_bench import load_panel, WARM, MIN_LEG, N_LAYERS  # noqa: E402
import strategies_20 as S  # noqa: E402

# 现实成本锚点（单边，小数）
ANCHORS = [
    ("maker_rebate", 0.0,   "做市返佣 -1bp + 滑点 1bp"),
    ("maker_plain",  3e-4,  "maker 2bp + 滑点 1bp"),
    ("taker_major",  5e-4,  "taker 4bp + 滑点 1bp（主流币）"),
    ("taker_tail",   12e-4, "taker 4bp + 滑点 8bp（长尾币，上轮假设）"),
    ("taker_extreme", 25e-4, "taker 4bp + 滑点 21bp"),
]


def raw_path(p, fn):
    """返回 (gross, turn, mask)，不含成本。"""
    n_d, n_s = p.n_d, p.n_s
    gross = np.full(n_d, np.nan)
    turn = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    for t in range(WARM, n_d - 1):
        w = fn(p, t)
        if w is None:
            continue
        gross[t] = float(w @ np.nan_to_num(p.ret[t + 1], nan=0.0))
        turn[t] = float(np.abs(w - prev).sum()) / 2.0
        prev = w
    m = np.isfinite(gross) & np.isfinite(turn)
    return gross[m], turn[m], m


def ann_at(gross, turn, cost):
    r = gross - turn * cost
    if r.size < 100 or np.any(1 + r <= 0):
        return float("nan")
    eq = np.prod(1 + r)
    return float(eq ** (365.0 / r.size) - 1) if eq > 0 else -1.0


def breakeven(gross, turn, lo=0.0, hi=200e-4, iters=60):
    """二分求 ann(c)=0 的 c。返回 (breakeven, 是否在区间内)。"""
    f_lo = ann_at(gross, turn, lo)
    f_hi = ann_at(gross, turn, hi)
    if not np.isfinite(f_lo):
        return float("nan"), "bad"
    if f_lo <= 0:
        return 0.0, "never_positive"      # 零成本都亏
    if f_hi > 0:
        return hi, "above_range"          # 200bp 仍为正
    a, b = lo, hi
    for _ in range(iters):
        mid = (a + b) / 2
        if ann_at(gross, turn, mid) > 0:
            a = mid
        else:
            b = mid
    return (a + b) / 2, "ok"


def main():
    p = load_panel()
    fund = np.load(SPRINT / "_tmp" / "funding_daily.npy")
    reg = S.registry(fund)

    print("=" * 118)
    print(f"成本敏感性矩阵   面板 {p.n_d} 天 × {p.n_s} 标的   {p.dates[0]} .. {p.dates[-1]}")
    print("=" * 118)

    rows = []
    for item in reg:
        g, tn, m = raw_path(p, item["fn"])
        if g.size < 100:
            continue
        be, status = breakeven(g, tn)
        full0 = ann_at(g, tn, 0.0)
        row = {
            "id": item["id"], "name": item["name"], "family": item["family"],
            "gross_ann": round(full0, 6),
            "turn": round(float(tn.mean()), 4),
            "cost_drag_12bp": round(float(tn.mean() * 12e-4 * 365), 6),
            "breakeven_bp": round(be * 1e4, 3) if np.isfinite(be) else None,
            "be_status": status,
            "ann_by_cost": {},
        }
        for tag, c, _ in ANCHORS:
            row["ann_by_cost"][tag] = round(ann_at(g, tn, c), 6)
        rows.append(row)

    # 按 breakeven 排序
    rows.sort(key=lambda r: -(r["breakeven_bp"] or -1))

    print("\n【按 breakeven 成本降序】—— 谁的 alpha 能扛住最贵的执行")
    print(f"{'策略':<20s} {'毛年化':>9s} {'换手':>6s} {'12bp拖累':>9s} "
          f"{'breakeven':>10s}  {'状态':<14s}")
    print("-" * 118)
    for r in rows:
        be = f"{r['breakeven_bp']:.1f}bp" if r["breakeven_bp"] is not None else "—"
        st = {"ok": "", "never_positive": "零成本亦亏",
              "above_range": ">200bp 仍正"}.get(r["be_status"], r["be_status"])
        print(f"{r['id'] + ' ' + r['name']:<20s} {r['gross_ann']:>+8.2%} "
              f"{r['turn']:>6.3f} {r['cost_drag_12bp']:>+8.2%} {be:>10s}  {st:<14s}")

    # 五档成本下还活着的
    print("\n" + "=" * 118)
    print("五档现实成本下的净年化（正数=活着）")
    print("=" * 118)
    hdr = f"{'策略':<20s}" + "".join(f"{t:>13s}" for t, _, _ in ANCHORS)
    print(hdr)
    print(f"{'':<20s}" + "".join(f"{str(int(c * 1e4)) + 'bp':>13s}" for _, c, _ in ANCHORS))
    print("-" * 118)
    for r in rows:
        line = f"{r['id'] + ' ' + r['name']:<20s}"
        for tag, _, _ in ANCHORS:
            v = r["ann_by_cost"][tag]
            mark = " " if v > 0 else " "
            line += f"{v:>+12.2%}{mark}"
        print(line)

    # 汇总：每个成本档位有几条活着
    print("\n" + "=" * 118)
    print("每个成本档位下存活的策略数")
    print("=" * 118)
    for tag, c, desc in ANCHORS:
        alive = [r for r in rows if r["ann_by_cost"][tag] > 0]
        names = ", ".join(f"{r['id']}" for r in alive)
        print(f"  {int(c * 1e4):>3d}bp  ({desc:<28s})  {len(alive):>2d} 条  {names}")

    # 关键：低换手 vs 高换手
    print("\n" + "=" * 118)
    print("换手率与成本韧性：为什么低换手策略能活")
    print("=" * 118)
    print(f"{'策略':<20s} {'换手':>6s} {'年换手次数':>10s} {'12bp年成本':>11s} "
          f"{'25bp年成本':>11s} {'毛年化':>9s}")
    print("-" * 118)
    for r in sorted(rows, key=lambda x: x["turn"]):
        print(f"{r['id'] + ' ' + r['name']:<20s} {r['turn']:>6.3f} "
              f"{r['turn'] * 365:>10.1f} {r['turn'] * 12e-4 * 365:>+10.2%} "
              f"{r['turn'] * 25e-4 * 365:>+10.2%} {r['gross_ann']:>+8.2%}")

    out = {"panel": {"days": p.n_d, "symbols": p.n_s},
           "anchors": [{"tag": t, "one_way_bp": c * 1e4, "desc": d}
                       for t, c, d in ANCHORS],
           "rows": rows,
           "alive_by_anchor": {
               tag: [r["id"] for r in rows if r["ann_by_cost"][tag] > 0]
               for tag, _, _ in ANCHORS}}
    with open(OUT / "A17_cost_sensitivity.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n→ {OUT / 'A17_cost_sensitivity.json'}")


if __name__ == "__main__":
    main()