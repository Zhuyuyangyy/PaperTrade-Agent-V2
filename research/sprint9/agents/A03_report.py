"""A03 报告表格生成器：从 _out/minute_signals.json 渲染 markdown 表格。

单独拆出来，保证报告里的数字一定是 JSON 里的数字，不是手抄的。
"""
from __future__ import annotations

import json
from pathlib import Path

S9 = Path(__file__).resolve().parents[1]
J = json.loads((S9 / "_out" / "minute_signals.json").read_text(encoding="utf-8"))

SIGS = ["rev_1", "rev_3", "rev_5", "rev_15", "rev_30", "volshock", "volrev_5"]
SYMS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
H = [1, 2, 3, 5, 10, 15, 30]


def fmt(x, nd=3, dash="—"):
    return dash if x is None else f"{x:.{nd}f}"


def table_decay():
    out = []
    for sym in SYMS:
        dec = J["symbols"][sym]["decay"]
        amp = J["symbols"][sym]["amplitude"]
        out.append(f"\n**{sym}**（信号幅度 = 平均 |过去收益|，bp）\n")
        out.append("| 信号 | 幅度 | " + " | ".join(f"h={h}" for h in H) + " |")
        out.append("|---|---|" + "---|" * len(H))
        for s in SIGS:
            cells = [fmt(dec[s][str(h)].get("gross_bp")) for h in H]
            out.append(f"| `{s}` | {amp[s]['mean_abs_bp']:.1f} | "
                       + " | ".join(cells) + " |")
    return "\n".join(out)


def table_summary():
    out = ["| 币 | 信号 | 峰值 h | 峰值毛收益 bp | 半衰期 h | 捕获率 | 越过 4bp | 越过 8bp | 越过 16bp |",
           "|---|---|---|---|---|---|---|---|---|"]
    for sym in SYMS:
        for s in SIGS:
            m = J["symbols"][sym]["decay"][s]["_summary"]
            out.append(
                f"| {sym} | `{s}` | {m['peak_h']} | {m['peak_gross_bp']:.3f} | "
                f"{fmt(m['half_life_h'], 1)} | "
                f"{fmt((m['capture_ratio'] or 0) * 100, 2)}% | "
                f"{'✅' if m['crosses_4bp'] else '❌'} | "
                f"{'✅' if m['crosses_8bp'] else '❌'} | "
                f"{'✅' if m['crosses_16bp'] else '❌'} |")
    return "\n".join(out)


def table_cost():
    """最优信号在三档成本下的净收益（含换手加权口径）。"""
    out = ["| 币 | 最好信号 | 最好 h | 毛收益 | 平摊 4bp | 平摊 8bp | 平摊 16bp "
           "| 换手加权 4bp | 换手加权 8bp |",
           "|---|---|---|---|---|---|---|---|---|"]
    for sym in SYMS:
        dec = J["symbols"][sym]["decay"]
        best = None
        for s in SIGS:
            for h in H:
                r = dec[s][str(h)]
                if r.get("gross_bp") is not None and (best is None
                                                     or r["gross_bp"] > best[2]):
                    best = (s, h, r["gross_bp"], r)
        s, h, g, r = best
        out.append(f"| {sym} | `{s}` | {h} | {g:.3f} | "
                   f"{r['net_bp_4']:.3f} | {r['net_bp_8']:.3f} | "
                   f"{r['net_bp_16']:.3f} | {r['net_turnover_bp_4']:.3f} | "
                   f"{r['net_turnover_bp_8']:.3f} |")
    return "\n".join(out)


def table_netcount():
    """全部 147 个组合里，净收益为正的有几个。"""
    rows = []
    for sym in SYMS:
        dec = J["symbols"][sym]["decay"]
        for s in SIGS:
            for h in H:
                r = dec[s][str(h)]
                if r.get("gross_bp") is None:
                    continue
                rows.append(r)
    pg = sum(1 for r in rows if r["gross_bp"] > 0)
    n4 = sum(1 for r in rows if r["net_bp_4"] > 0)
    n8 = sum(1 for r in rows if r["net_bp_8"] > 0)
    nn = sum(1 for r in rows if r["net_turnover_bp_4"] > 0)
    return (f"| 组合总数 | 毛收益 > 0 | 扣 4bp > 0 | 扣 8bp > 0 | 换手加权 4bp > 0 |\n"
            f"|---|---|---|---|---|\n"
            f"| {len(rows)} | {pg} | {n4} | {n8} | {nn} |")


def table_daily_nonoverlap():
    out = ["| 币 | 信号 | h=5 毛 | h=5 alpha | h=5 t(NW) | h=30 毛 | h=30 alpha | h=30 t(NW) |",
           "|---|---|---|---|---|---|---|---|"]
    for sym in SYMS:
        rec = J["daily"]["perp_daily"][sym]
        for n in (5, 15, 30):
            a = rec["signals"][f"rev_{n}"]["5"]
            b = rec["signals"][f"rev_{n}"]["30"]
            out.append(f"| {sym} | `rev_{n}` | {a['gross_bp']:.1f} | "
                       f"{a['alpha_bp']:.1f} | {fmt(a['t_nw'], 2)} | "
                       f"{b['gross_bp']:.1f} | {b['alpha_bp']:.1f} | "
                       f"{fmt(b['t_nw'], 2)} |")
    return "\n".join(out)


def table_alpha():
    """beta 调整后的 alpha（每笔），NW 修正后的 t 值，换手。"""
    out = ["| 币 | 信号 | h | 毛收益 | alpha | β | t(NW) | 每笔翻转次数 |",
           "|---|---|---|---|---|---|---|---|"]
    for sym in SYMS:
        dec = J["symbols"][sym]["decay"]
        for s in ["rev_5", "rev_15", "volshock", "volrev_5"]:
            for h in (5, 15):
                r = dec[s][str(h)]
                if r.get("gross_bp") is None:
                    continue
                out.append(f"| {sym} | `{s}` | {h} | {r['gross_bp']:.3f} | "
                           f"{r['alpha_bp']:.3f} | {r['beta']:.3f} | "
                           f"{fmt(r['t_nw'], 2)} | "
                           f"{r['flips_per_trade']:.2f} |")
    return "\n".join(out)


def table_daily():
    out = []
    for lbl, name in (("perp_daily", "永续日线"), ("spot_daily", "现货日线")):
        out.append(f"\n**{name}**（反转头寸的毛收益 bp；括号内为同期买入持有）\n")
        out.append("| 币 | 信号 | h=1 | h=2 | h=3 | h=5 | h=10 | h=30 |")
        out.append("|---|---|---|---|---|---|---|---|")
        for sym in SYMS:
            rec = J["daily"][lbl][sym]
            for n in (1, 3, 5, 15, 30):
                cells = []
                for h in (1, 2, 3, 5, 10, 30):
                    r = rec["signals"][f"rev_{n}"][str(h)]
                    if r.get("gross_bp") is None:
                        cells.append("—")
                    else:
                        cells.append(f"{r['gross_bp']:.1f}"
                                     f"({r['buy_hold_bp']:.0f})")
                out.append(f"| {sym} | `rev_{n}` | " + " | ".join(cells) + " |")
    return "\n".join(out)


def table_placebo():
    out = ["| 币 | 信号 | 真信号 h=5 | 安慰剂(滞后1根) h=5 |", "|---|---|---|---|"]
    for sym in SYMS:
        dec = J["symbols"][sym]["decay"]
        for s in SIGS:
            a = dec[s]["5"].get("gross_bp")
            b = dec[s]["placebo_lag1_h5"].get("gross_bp")
            out.append(f"| {sym} | `{s}` | {fmt(a)} | {fmt(b)} |")
    return "\n".join(out)


def table_quintile():
    out = []
    for sym in ("BTCUSDT", "SOLUSDT"):
        q = J["symbols"][sym]["quintiles"]
        out.append(f"\n**{sym}** 五分组前瞻收益（bp，q5 = 过去跌最狠）\n")
        out.append("| 信号 | h | Q1 | Q2 | Q3 | Q4 | Q5 | 多空(q5−q1) |")
        out.append("|---|---|---|---|---|---|---|---|")
        for s in ("rev_5", "rev_15"):
            for h in ("1", "5", "15"):
                x = q[s][h]
                out.append(f"| `{s}` | {h} | " + " | ".join(
                    f"{x['q%d' % k]['mean_bp']:.3f}" for k in range(1, 6))
                    + f" | {x['ls_q5_minus_q1_bp']:.3f} |")
    return "\n".join(out)


if __name__ == "__main__":
    print("### 1. 衰减曲线\n"); print(table_decay())
    print("\n### 2. 摘要\n"); print(table_summary())
    print("\n### 3. 成本\n"); print(table_cost())
    print("\n### 3b. 净收益为正的组合数\n"); print(table_netcount())
    print("\n### 4. alpha\n"); print(table_alpha())
    print("\n### 5. 日线\n"); print(table_daily())
    print("\n### 5b. 日线去重叠\n"); print(table_daily_nonoverlap())
    print("\n### 6. 安慰剂\n"); print(table_placebo())
    print("\n### 7. 分位数\n"); print(table_quintile())
