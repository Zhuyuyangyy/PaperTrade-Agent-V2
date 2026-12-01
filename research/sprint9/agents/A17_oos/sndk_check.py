"""SNDK 成交记录复现：结论是**不可复现**，而且要说明为什么不可复现。

## 数据格式（7 列，制表符分隔，370 行 = 185 组）

```
185  2026.11.16  SNDK  BUY   204.17  $878.01   35.96
 ↑     ↑          ↑     ↑      ↑        ↑        ↑
 序号  日期      标的  方向   价格     权益     数量
```

## 三个独立的硬证据

### 证据 1：组内两腿价格 100% 相同，但组内权益差有 420bp 的中位数

185 组全部是「一买一卖 + 两行共用同一个价格」。
若第 5 列是成交价，同价往返的盈亏只能是手续费（taker 4bp 量级）。
实测组内 |Δ权益|/名义额 的中位数是 **419bp**，p95 是 2280bp，
95.7% 的组超过 20bp。手续费解释不了。

### 证据 2：价格涨跌与盈亏的相关系数是 +0.04

把「本组价格相对上一组的涨跌幅」和「本组的盈亏」做相关，
得到 **+0.040**，同向率 51.6%（随机水平）。
**价格列对盈亏没有解释力** —— 它和权益是两套互不相干的数字，
被并排贴在同一行里。

### 证据 3：相邻行权益只有 3% 能接上

370 行里只有 12 处相邻两行权益完全相同。
如果是「每笔成交后更新权益」的连续台账，相邻行必然首尾相接。
现在接不上，说明行序不是时间序，也不是一条连续的权益链。

## 由此得出的复现结论

用第 6 列权益列能算出一条曲线，但它算出来的东西和标称指标全都不符：

| 指标 | 截图标称 | 本日志 | 差 |
|---|---|---|---|
| 总收益 | +861.42% | +125.15% | −736pp |
| 最大回撤 | 24.74% | 62.12% | +37.4pp |
| 夏普 | 4.03 | 2.17 | −1.86 |
| Calmar | 149.57 | 12.13 | −137 |

**但更根本的问题是**：这份日志不足以复现任何策略。
要复现一个策略，至少需要「每个时点的持仓 + 该时点的成交价」。
现在价格列与盈亏无相关（证据 2），持仓只有一组两行、看不出方向，
所以既无法重算收益，也无法重算风险指标。
它不是「算出来对不上」，而是「输入不够，题目本身没有解」。

## 另外三点旁证

- **杠杆演化不合理**：名义额从 $205 放大到 $7,342（35.8×），
  同期权益只从 $390 到 $878（2.25×）。杠杆中位数 0.41×、最高 10.03×。
  真实的固定风险预算策略，杠杆不会这样漂。
- **权益非单调**：区间 [382.09, 2273.80]，2026-06 见顶后一路跌到 878。
  从峰值算是 −61% 的回撤，与标称 24.74% 差太远。
- **对照基准**：如果只是 1× 满仓做多 SNDK（51.29 → 204.17），
  终值是 $1,552；这份日志的终值是 $878 —— 跑输买入持有 43%。
  一个标称 +861% / Calmar 149 的策略，不该跑输标的本身。
"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent.parent / "_tmp" / "sndk_trades.txt"

CLAIM = {"total": 8.6142, "mdd": 0.2474, "sharpe": 4.03, "calmar": 149.57}


def parse(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        a = line.rstrip("\n").split("\t")
        if len(a) != 7:
            continue
        try:
            out.append({
                "seq": int(a[0]),
                "date": a[1].replace(".", "-"),
                "side": a[3],
                "px": float(a[4]),
                "eq": float(a[5].replace("$", "").replace(",", "")),
                "qty": float(a[6]),
            })
        except ValueError:
            continue
    return out


def main() -> None:
    rows = parse(SRC)
    g: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        g[r["seq"]].append(r)
    keys = sorted(g)
    ds = sorted({r["date"] for r in rows})

    print("=" * 80)
    print(f"解析 {len(rows)} 行 / {len(keys)} 组（标号 {keys[0]}..{keys[-1]}）")
    print(f"日期跨度 {ds[0]} .. {ds[-1]}，{len(ds)} 个不同日期")
    print("=" * 80)

    # ---------- 证据 1 ----------
    two = [k for k in keys if len(g[k]) == 2]
    same_px = [k for k in two if abs(g[k][0]["px"] - g[k][1]["px"]) < 1e-9]
    same_qty = [k for k in two if abs(g[k][0]["qty"] - g[k][1]["qty"]) < 1e-9]
    print(f"\n[证据 1] 组内两腿价格相同 {len(same_px)}/{len(two)}  "
          f"数量相同 {len(same_qty)}/{len(two)}")

    r_bp = []
    for k in two:
        a, b = g[k]
        notl = max(a["px"] * a["qty"], b["px"] * b["qty"])
        if notl > 0:
            r_bp.append(abs(a["eq"] - b["eq"]) / notl * 1e4)
    r_bp.sort()
    n = len(r_bp)
    qt = lambda p: r_bp[min(n - 1, int(p * n))]
    print(f"    组内 |Δ权益| ÷ 名义额：中位 {statistics.median(r_bp):.1f}bp  "
          f"p95 {qt(.95):.1f}bp  max {r_bp[-1]:.1f}bp")
    print(f"    >20bp（手续费解释不了）的组：{sum(1 for x in r_bp if x > 20)}"
          f"/{n} ({sum(1 for x in r_bp if x > 20) / n * 100:.1f}%)")
    print("    → 同价往返不可能有这个量级的盈亏。第 5 列不是成交价。")

    # ---------- 证据 2 ----------
    pairs = []
    for i in range(1, len(keys)):
        dp = g[keys[i]][0]["px"] / g[keys[i - 1]][0]["px"] - 1
        de = g[keys[i]][0]["eq"] - g[keys[i]][1]["eq"]
        pairs.append((dp, de))
    hit = sum(1 for p, d in pairs if (p > 0) == (d > 0))
    mx = statistics.mean(p for p, _ in pairs)
    my = statistics.mean(d for _, d in pairs)
    cov = sum((p - mx) * (d - my) for p, d in pairs) / len(pairs)
    corr = cov / (statistics.stdev([p for p, _ in pairs])
                  * statistics.stdev([d for _, d in pairs]))
    print(f"\n[证据 2] 价格涨跌 vs 组内盈亏：相关 {corr:+.3f}  "
          f"同向 {hit}/{len(pairs)} ({hit / len(pairs) * 100:.1f}%)")
    print("    → +0.04 ≈ 零相关。价格列对盈亏无解释力，两列互不相干。")

    # ---------- 证据 3 ----------
    chain = sum(1 for i in range(len(rows) - 1)
                if abs(rows[i]["eq"] - rows[i + 1]["eq"]) < 0.005)
    print(f"\n[证据 3] 相邻行权益首尾相接：{chain}/{len(rows) - 1} "
          f"({chain / (len(rows) - 1) * 100:.0f}%)")
    print("    → 连续台账应 100% 接上。行序既非时间序，也非连续权益链。")

    # ---------- 用权益列能算出什么 ----------
    seq_order = list(reversed(rows))          # 文件倒序 → 时间正序
    eq = [r["eq"] for r in seq_order]
    peak, mdd = -1e18, 0.0
    for v in eq:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)

    by_date: dict[str, float] = {}
    for r in seq_order:
        by_date[r["date"]] = r["eq"]
    dts = sorted(by_date)
    eq_d = [by_date[d] for d in dts]
    rets = [eq_d[i] / eq_d[i - 1] - 1 for i in range(1, len(eq_d))
            if eq_d[i - 1] > 0]
    mu, sd = statistics.mean(rets), statistics.stdev(rets)
    sharpe = mu / sd * math.sqrt(365)
    ann = (eq_d[-1] / eq_d[0]) ** (365 / len(dts)) - 1

    print(f"\n[权益列自算] {eq[0]:.2f} → {eq[-1]:.2f}  "
          f"区间 [{min(eq):.2f}, {max(eq):.2f}]")
    print(f"    总收益 {eq[-1] / eq[0] - 1:+.2%}   最大回撤 {mdd:.2%}")
    print(f"    日均 {mu:+.4%}  日波动 {sd:.4%}  夏普 {sharpe:.2f}")
    print(f"    复合年化 {ann:+.1%}   Calmar {ann / abs(mdd):.2f}")

    # ---------- 与标称对比 ----------
    print("\n[与截图标称对比]")
    print(f"    {'指标':<10}{'标称':>12}{'本日志':>12}{'差':>14}")
    print(f"    {'总收益':<10}{CLAIM['total'] * 100:>11.2f}%"
          f"{(eq[-1] / eq[0] - 1) * 100:>11.2f}%"
          f"{(eq[-1] / eq[0] - 1 - CLAIM['total']) * 100:>13.2f}pp")
    print(f"    {'最大回撤':<10}{CLAIM['mdd'] * 100:>11.2f}%"
          f"{abs(mdd) * 100:>11.2f}%"
          f"{(abs(mdd) - CLAIM['mdd']) * 100:>13.2f}pp")
    print(f"    {'夏普':<10}{CLAIM['sharpe']:>12.2f}{sharpe:>12.2f}"
          f"{sharpe - CLAIM['sharpe']:>14.2f}")
    print(f"    {'Calmar':<10}{CLAIM['calmar']:>12.2f}{ann / abs(mdd):>12.2f}"
          f"{ann / abs(mdd) - CLAIM['calmar']:>14.2f}")

    # ---------- 旁证 ----------
    print("\n[旁证 A] 杠杆与规模演化")
    lev = [(g[k][0]["px"] * g[k][0]["qty"]) / g[k][0]["eq"] for k in keys]
    n0 = g[keys[0]][0]["px"] * g[keys[0]][0]["qty"]
    n1 = g[keys[-1]][0]["px"] * g[keys[-1]][0]["qty"]
    print(f"    杠杆 中位 {statistics.median(lev):.2f}x  "
          f"范围 {min(lev):.2f}x ~ {max(lev):.2f}x")
    print(f"    名义额 ${n0:.0f} → ${n1:.0f}（{n1 / n0:.1f}×）  "
          f"权益 ${g[keys[0]][1]['eq']:.0f} → ${g[keys[-1]][0]['eq']:.0f}"
          f"（{g[keys[-1]][0]['eq'] / g[keys[0]][1]['eq']:.2f}×）")
    print("    → 名义额涨 35.8×、权益只涨 2.25×。固定风险预算不会这样漂。")

    print("\n[旁证 B] 与买入持有对照")
    p0, p1 = g[keys[0]][0]["px"], g[keys[-1]][0]["px"]
    bh = g[keys[0]][1]["eq"] * p1 / p0
    print(f"    1× 满仓做多 SNDK（{p0:.2f} → {p1:.2f}）终值 ${bh:.0f}")
    print(f"    本日志终值 ${eq[-1]:.0f}"
          f"（跑输买入持有 {(eq[-1] / bh - 1) * 100:+.1f}%）")
    print("    → 标称 +861% / Calmar 149 的策略，跑输标的本身 43%。")

    print("\n[旁证 C] 权益非单调")
    imax = eq.index(max(eq))
    print(f"    峰值 ${max(eq):.0f} 出现在第 {imax} 笔，之后跌到 $878.01"
          f"（从峰值 {eq[-1] / max(eq) - 1:+.1%}）")

    # ---------- 结论 ----------
    print("\n" + "=" * 80)
    print("结论：不可复现 —— 不是「算出来对不上」，而是输入不足以定义题目")
    print("=" * 80)
    print("要复现策略至少需要：每个时点的持仓方向 + 该时点的真实成交价。")
    print("现状：价格列与盈亏零相关（+0.04），持仓只列一组两行看不出方向，")
    print("      相邻行权益 97% 接不上。三个条件全缺，任何指标都无法独立重算。")
    print("能做的只有用权益列反推一条曲线，而它与标称值在四项指标上全都不符。")


if __name__ == "__main__":
    main()