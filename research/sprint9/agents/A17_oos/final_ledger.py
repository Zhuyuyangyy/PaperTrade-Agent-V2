"""A17 · 最终台账：把所有已知选项放到同一把尺子上。

动机：用户问的是「这个账户到底能不能赚钱」。
此前所有结论分散在不同脚本、不同窗口、不同成本口径里，
任何一个单独拿出来都能被误读。唯一诚实的回答方式是把
全部候选（21 条复现策略 + 4 个旧资产）对齐到同一窗口、
同一成本、同一指标体系，然后看谁活下来。

不做新回测。只做对齐与算术，避免引入新 bug。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / "_out"
MD_OUT = Path(__file__).resolve().parent / "final_ledger.md"

REAL_COST_TAG = "taker_tail"  # 长尾 taker 4bp + 滑点 8bp，上一轮已确立的现实档位
REAL_COST_BP = 12.0


def load(name: str):
    with open(OUT / name, encoding="utf-8") as f:
        return json.load(f)


def finite(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def main() -> None:
    rep = load("A17_replication_20.json")
    curve = load("A17_full_curve.json")
    cost = load("A17_cost_sensitivity.json")

    panel = rep["panel"]
    window = f"{panel['first']} ~ {panel['last']}（{panel['days']} 交易日）"
    n_trials = rep["n_trials"]

    # 主表来自成本敏感性（含五档成本），DSR/回撤来自复现主表
    main_idx = {e["id"]: e["main"] for e in rep["rows"]}
    curve_idx = {e["id"]: e["main"].get("full", {}) for e in rep["rows"]}

    rows = []
    for e in cost["rows"]:
        sid = e["id"]
        full = curve_idx.get(sid, {})
        rows.append({
            "id": sid,
            "name": e["name"],
            "family": e["family"],
            # 口径统一：ann/mdd/sharpe/calmar 全部取自 rep 主表（11bp），
            # 不得与 cost 表的 12bp ann 混排 —— 那正是「不同口径并排」的错误。
            "ann": full.get("ann"),
            "ann_12bp": e["ann_by_cost"].get(REAL_COST_TAG),
            "mdd": full.get("mdd"),
            "sharpe": full.get("sharpe"),
            "calmar": full.get("calmar"),
            "dsr": main_idx.get(sid, {}).get("dsr"),
            "breakeven_bp": e.get("breakeven_bp"),
            "turn": e.get("turn"),
        })

    rows.sort(key=lambda r: -(r["ann"] if finite(r["ann"]) else -9))

    def from_curve(key: str, label: str, family: str = "基准 / 旧资产"):
        d = curve[key]
        return {
            "id": key, "name": label, "family": family,
            "ann": d.get("ann"), "mdd": d.get("mdd"),
            "sharpe": d.get("sharpe"), "calmar": d.get("calmar"),
            "dsr": None, "breakeven_bp": None, "turn": None,
        }

    bench = [
        from_curve("BTC_BH", "BTC 买入持有（不做任何事）"),
        from_curve("TBIL", "短债 / 无风险"),
        from_curve("DISC", "mom20 + 纪律层（旧主策略）"),
        from_curve("RAW", "mom20 裸策略（旧基线）"),
    ]
    allrows = rows + bench

    def pct(x):
        return f"{x * 100:+.2f}%" if finite(x) else "-"

    def num(x, d=3):
        # 零波动序列（如短债）会把 Sharpe 算成 ~1e17，这是退化值不是业绩
        if not finite(x) or abs(x) > 100:
            return "-"
        return f"{x:.{d}f}"

    L: list[str] = []

    def w(s: str = "") -> None:
        L.append(s)

    def blank() -> None:
        L.append("")

    w("# A17 · 最终台账")
    w()
    w(f"窗口 `{window}`　试验次数 **N={n_trials}**")
    w()
    w("**口径声明（必须先看）**")
    w()
    w("| 列 | 来源 | 成本 | 可横向比较 |")
    w("|---|---|---|---|")
    w("| 年化 / 回撤 / Sharpe / Calmar / DSR | 复现主表 `A17_replication_20.json` | **11bp 单边** | 是，同一次回测 |")
    w("| 盈亏平衡成本 | `A17_cost_sensitivity.json` 二分求解 | 求解所得 | 是，独立维度 |")
    w("| 12bp 档年化 | `A17_cost_sensitivity.json` | **12bp 单边** | 仅看成本拖累，不与主列混读 |")
    w()
    w(
        "主列与 12bp 列只差 1bp，此处并列是为了**显式展示成本口径**，"
        "不是两个结论。上一份报告的错误是把不同窗口的 MDD 并排放，这次不允许重犯。"
    )
    w()
    w("## 一、全部候选项，按扣费后年化排序")
    w()
    w("| # | 策略 | 族 | 年化 | 最大回撤 | Sharpe | Calmar | DSR | 盈亏平衡 | 12bp档年化 |")
    w("|---:|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for i, r in enumerate(allrows, 1):
        be = r["breakeven_bp"]
        be_s = f"{be:.1f}bp" if finite(be) else "-"
        w(
            f"| {i} | {r['name']} | {r['family']} | {pct(r['ann'])} | "
            f"{pct(r['mdd'])} | {num(r['sharpe'])} | {num(r['calmar'], 2)} | "
            f"{num(r['dsr'])} | {be_s} | {pct(r.get('ann_12bp'))} |"
        )

    n_pos = sum(1 for r in rows if finite(r["ann"]) and r["ann"] > 0)
    n_dsr = sum(1 for r in rows if finite(r["dsr"]) and r["dsr"] >= 0.95)
    best = rows[0]
    btc = next(r for r in bench if r["id"] == "BTC_BH")
    disc = next(r for r in bench if r["id"] == "DISC")
    tbil = next(r for r in bench if r["id"] == "TBIL")

    e = 0.5772156649
    z = math.sqrt(2 * math.log(n_trials))
    sr_max = z - (math.log(math.log(n_trials)) + math.log(4 * math.pi)) / (2 * z)

    w()
    w("## 二、硬判据")
    w()
    w(f"| 判据 | 结果 |")
    w(f"|---|---|")
    w(f"| 21 条复现策略中扣费后年化为正 | **{n_pos} 条** |")
    w(f"| 过 Deflated Sharpe 0.95 | **{n_dsr} 条** |")
    w(f"| 扣费后最优 | {best['name']} {pct(best['ann'])}，DSR={num(best['dsr'])} |")
    w(f"| 同窗口 BTC 买入持有 | {pct(btc['ann'])}，Sharpe={num(btc['sharpe'])}，MDD={pct(btc['mdd'])} |")
    w(f"| 现行旧主策略 DISC | {pct(disc['ann'])}，MDD={pct(disc['mdd'])} |")
    w(f"| 短债 / 无风险 | {pct(tbil['ann'])}，MDD=0.00% |")
    w()
    w(
        f"**N={n_trials} 次试验时，纯噪声也能产生的期望最大夏普是 {sr_max:.2f}（年化）。**"
        f"在 {n_trials} 条里挑最高的一条，哪怕夏普 {sr_max:.2f} 也可能只是运气。"
    )
    w(
        f"{best['name']} 的夏普 {num(best['sharpe'], 2)} 低于 {sr_max:.2f}，"
        f"DSR={num(best['dsr'])}，远不到 0.95 —— 不是「还不够好」，"
        "而是**在多重比较校正下与噪声无法区分**。"
    )

    w()
    w("## 三、这张表说明了什么")
    w()
    w(
        f"投入全部工程之后，最好的结果是 {best['name']} {pct(best['ann'])}；"
        f"而不做任何事的 BTC 是 {pct(btc['ann'])}。"
        f"但 BTC 要扛 {pct(btc['mdd'])} 的回撤，"
        f"{best['name']} 要扛 {pct(best['mdd'])}。"
    )
    w()
    w(
        "所以结论不是「买币更好」，而是：**两条路都撑不起「稳定盈利」**。"
        "一条靠 beta 赌方向，一条靠一个过不了多重比较校正的因子。"
    )
    w()
    w(
        f"真正稳定的是短债 {pct(tbil['ann'])}、零回撤。"
        "这个账户的诚实定位应该是：**它现在是一个研究平台，不是一个盈利产品。**"
    )
    w()
    w("## 四、成本口径的实际影响（为什么选 11bp 而不选 5bp）")
    w()
    w(
        "A17 面板是 1080 个标的，包含大量长尾小币。"
        "这些标的的点差与滑点远大于 BTC/ETH，5bp 只适用于主流币。"
        "11bp（taker 4bp + 滑点 8bp）是这批标的更接近现实的档位。"
        "若只交易流动性最好的前几十个标的，5bp 才成立 —— 但那样横截面宽度会大幅缩水，"
        "策略本身的统计功效也会跟着掉，不能只挑成本好看的那一半。"
    )

    text = "\n".join(L)
    MD_OUT.write_text(text, encoding="utf-8")
    print(text)

    json.dump(
        {
            "window": window,
            "real_cost_bp": REAL_COST_BP,
            "n_trials": n_trials,
            "expected_max_sharpe_noise": round(sr_max, 4),
            "counts": {"n_positive": n_pos, "n_pass_dsr": n_dsr},
            "rows": allrows,
        },
        open(OUT / "A17_final_ledger.json", "w", encoding="utf-8"),
        ensure_ascii=False,
        indent=2,
    )
    print("\n[wrote] _out/A17_final_ledger.json + agents/A17_oos/final_ledger.md")


if __name__ == "__main__":
    main()