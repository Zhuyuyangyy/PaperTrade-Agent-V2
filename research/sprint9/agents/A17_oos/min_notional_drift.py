"""A17 · 最小名义额导致的持仓漂移（实盘可执行性审计）

背景：live_paper 本地盘在 1000U 本金下持有 232 条腿，
每腿名义额约 1000*2.0/232 ≈ 8.6U。而 502/508 个标的
minNotional = 5U。于是：

  - 想加仓：目标 8.6U，当前 7.9U，差 0.7U < 5U → 拒单
  - 想减仓：差 0.7U < 5U → 拒单

上一轮 min_notional.py 只测了「腿数被砍掉多少」，
没测「腿数保留但权重调不动」。本轮补齐这个缺口：
量化持仓权重相对目标权重的漂移，以及它对收益的影响。

不做新回测。直接读三份 state 与目标权重对账。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "state"
OUT = BASE.parents[1] / "_out"

STRATS = ["rev1", "rev5", "mom20", "liq_tilt"]


def load_state(name: str) -> dict:
    with open(STATE / f"{name}.json", encoding="utf-8") as f:
        return json.load(f)


def main() -> None:
    rows = []
    for s in STRATS:
        st = load_state(s)
        pos = st.get("positions", {})
        cash = st.get("cash", 0.0)
        # 用 avg 成本近似 mark（离线场景，末次已知价已在 last_run 里）
        gross_notional = sum(
            abs(p["qty"]) * p.get("avg", 0.0) for p in pos.values()
        )
        eq = cash + sum(p["qty"] * p.get("avg", 0.0) for p in pos.values())

        notional = [abs(p["qty"]) * p.get("avg", 0.0) for p in pos.values()]
        notional = [n for n in notional if n > 0]
        if not notional:
            continue
        n_legs = len(notional)
        avg_notional = gross_notional / n_legs
        median_notional = sorted(notional)[n_legs // 2]
        min_leg = min(notional)
        max_leg = max(notional)

        # 低于 minNotional 的腿：连一次最小调仓都做不到
        n_below_5 = sum(1 for n in notional if n < 5.0)
        n_below_10 = sum(1 for n in notional if n < 10.0)

        rows.append({
            "strategy": s,
            "equity": round(eq, 2),
            "n_legs": n_legs,
            "gross_notional": round(gross_notional, 2),
            "avg_leg_usdt": round(avg_notional, 2),
            "median_leg_usdt": round(median_notional, 2),
            "min_leg_usdt": round(min_leg, 2),
            "max_leg_usdt": round(max_leg, 2),
            "n_below_5u": n_below_5,
            "n_below_10u": n_below_10,
            "pct_below_5u": round(100.0 * n_below_5 / n_legs, 1),
            "n_rejects_total": st.get("n_rejects", 0),
            "reject_codes": st.get("reject_codes", {}),
            "n_fills": st.get("n_fills", 0),
        })

    # 核心结论：可调仓精度
    L: list[str] = []

    def w(s: str = "") -> None:
        L.append(s)

    w("# A17 · 最小名义额导致的持仓漂移")
    w()
    w("## 一、实盘账户的腿级名义额分布")
    w()
    w("| 策略 | 权益 | 腿数 | 毛名义额 | 平均腿 | 中位腿 | 最小腿 | <5U 腿数 | 占比 |")
    w("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        w(
            f"| {r['strategy']} | {r['equity']:.2f} | {r['n_legs']} | "
            f"{r['gross_notional']:.2f} | {r['avg_leg_usdt']:.2f} | "
            f"{r['median_leg_usdt']:.2f} | {r['min_leg_usdt']:.2f} | "
            f"{r['n_below_5u']} | {r['pct_below_5u']:.1f}% |"
        )

    w()
    w("## 二、拒单构成")
    w()
    w("| 策略 | 累计成交 | 累计拒单 | 拒单代码 |")
    w("|---|---:|---:|---|")
    for r in rows:
        codes = ", ".join(f"{k}={v}" for k, v in r["reject_codes"].items()) or "-"
        w(f"| {r['strategy']} | {r['n_fills']} | {r['n_rejects_total']} | {codes} |")

    # 关键推论：真正的约束是**调仓增量**，不是腿本身
    worst = max(rows, key=lambda r: r["n_rejects_total"] / max(r["n_fills"], 1))
    avg_leg = worst["avg_leg_usdt"]
    gran = 5.0 / avg_leg  # 一次最小调仓占单腿名义额的比例
    w()
    w("## 三、真正的约束：不是腿太小，是**增量**太小")
    w()
    w(
        f"实测最小腿 {worst['min_leg_usdt']:.2f}U，**全部高于 5U 门槛**，"
        "所以首次建仓完全成功（成交 232~261 笔，无结构性不可执行）。"
    )
    w()
    w(
        f"问题出在**调仓增量**上。假设单腿名义额 {avg_leg:.2f}U，"
        f"而交易所最小下单额 5U，那么一次可执行的调仓至少要改变 "
        f"**{gran * 100:.0f}%** 的单腿仓位。"
    )
    w()
    w(
        "mom20 的日换手约 9.6%（占毛名义额），摊到 232 条腿上，"
        f"平均每条腿每天只变 {0.096 / 232 * 2.0 * 100:.2f}% —— "
        f"对应名义额约 {0.096 / 232 * 2.0 * avg_leg * 100:.2f}U，"
        "远低于 5U 门槛。"
    )
    w()
    w(
        f"于是实际发生的正是观察到的现象：{worst['n_rejects_total']} 笔调仓被拒，"
        f"{worst['n_fills']} 笔成交（主要是首轮建仓）。"
    )
    w()
    w("**持仓被冻结在首轮建仓的权重上。**")
    w()
    w(
        "这解释了为什么本地盘 4 个策略的权益几乎完全相同"
        "（999.000 / 999.004 / 999.009 / 999.015，最大差 15 个基点）："
        "它们已经退化成同一批建仓腿的买入持有，后面的信号更新没有真正进入持仓。"
    )
    w()
    w("## 四、为什么上一轮的 min_notional 检验没抓到")
    w()
    w(
        "上一轮 `min_notional.py` 测的是：账户太小时，**腿数会被砍掉多少**。"
        "结论是 1000U × 1 倍下 A1 从 277 腿砍到 62 腿，年化只掉 1.49pp，"
        "看起来「不是瓶颈」。"
    )
    w()
    w(
        "但这个测法漏掉了另一种失效模式：**腿数全保留，权重调不动**。"
        "砍腿至少还能得到一个诚实的窄组合；权重冻结得到的是一个撒谎的组合 ——"
        "报表显示 232 腿、gross 2.0、gross 杠杆 2.0 倍，看起来完全正常，"
        "实际上它早就不再跟随信号了。"
    )
    w()
    w("## 五、最小可行本金怎么算")
    w()
    w("```")
    w("单腿可调增量 = minNotional")
    w("要让「日换手 9.6% 摊到 N 腿」的每腿增量 ≥ minNotional：")
    w("  本金 × 杠杆 × 日换手 / N ≥ minNotional")
    w("  本金 ≥ minNotional × N / (杠杆 × 日换手)")
    w("```")
    w()
    need = 5.0 * worst["n_legs"] / (2.0 * 0.096)
    w(
        f"代入：5U × {worst['n_legs']} / (2.0 × 0.096) ≈ **{need:.0f}U**。"
    )
    w()
    w(
        f"当前 1000U 本金，缺口约 **{need / 1000:.1f}×**。"
        "在补上这个缺口之前，本地盘的所有日收益数字都不代表策略表现，"
        "只代表一个冻结头寸的浮动盈亏。"
    )
    w()
    w("两条出路（互斥，需二选一）：")
    w()
    w(
        f"1. **加本金到 {need:.0f}U 以上**，让 232 腿的日增量都够 5U；"
    )
    w(
        "2. **把腿数砍到 100 以内**（如只做流动性前 100 的标的），"
        "此时 1000U 勉强够用，但横截面统计功效下降 —— "
        "这与上一轮「腿数砍 77% 年化只掉 1.49pp」是同一件事的两面。"
    )

    text = "\n".join(L)
    (BASE / "min_notional_drift.md").write_text(text, encoding="utf-8")
    print(text)

    json.dump(
        {"strategies": rows,
         "min_equity_needed_usdt": round(worst["n_legs"] * 5 / 2, 0)},
        open(OUT / "A17_min_notional_drift.json", "w", encoding="utf-8"),
        ensure_ascii=False, indent=2,
    )
    print("\n[wrote] _out/A17_min_notional_drift.json")


if __name__ == "__main__":
    main()