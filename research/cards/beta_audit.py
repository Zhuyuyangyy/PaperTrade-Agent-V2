"""30 张卡的 beta 审计：把「跑不跑得出来」这个问题问对。

## P0-B 当年怎么答的，以及为什么不够

P0-B 的分层：

    132 配置（4h）→ 均值正 39 → CI 下界正 3 → PASS 2 → BH 后 0

结论是「一张都过不了」。但那个判据问的是「均值是否 > 0」，
**对 beta 没有免疫力**——样本期加密整体波动巨大，任何有净方向暴露的
卡在某个币某段行情里都能做出正均值。

TSMOM 那轮已经证明这一点：组合层 10/25 过 BH，但 beta 检验
（vs 同期限持有）显示 51% 跑赢 = 掷硬币。所以「过 BH」不等于有 alpha。

## 这里问的新问题

对每一张卡的每一个配置：

    平均持仓 bar 数 ≈ exposure × n_bars / n_trades
    同期限持有该币的期望收益 = 该币每 bar 平均收益 × 平均持仓 bar 数
    超额 = 卡的实际每笔净收益 − 同期限持有收益

**只有当超额显著 > 0，才说明这张卡提供了持有之外的额外信息。**

## 判据分三层，与 P0-B 并列报告

1. 均值 > 0         —— 最宽松，P0-B 已经报过（39/120）
2. 均值 CI 下界 > 0 —— P0-B 的 PASS 层（2/120）
3. **超额 CI 下界 > 0** —— 本轮新增，真正回答「有没有 alpha」

第 3 层仍要过 BH，因为同时检验了 120 个配置。
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(ROOT), str(ROOT / "research" / "external")):
    if p not in sys.path:
        sys.path.insert(0, p)

import evidence as EV     # noqa: E402

OUT = HERE / "_out"
DATA = HERE / "data"
TIMEFRAMES = ("4h", "1h", "15m")


def load_tf(tf: str) -> list[dict]:
    p = OUT / f"cards_{tf}.json"
    if not p.is_file():
        return []
    return json.loads(p.read_text(encoding="utf-8")).get("results", [])


def read_closes(tf: str, symbol: str) -> list[float]:
    p = DATA / f"{symbol}_{tf}.csv"
    if not p.is_file():
        return []
    out = []
    with p.open(encoding="utf-8") as fh:
        next(fh, None)
        for line in fh:
            parts = line.strip().split(",")
            if len(parts) >= 5:
                try:
                    out.append(float(parts[4]))
                except ValueError:
                    continue
    return out


def bh_per_bar(closes: list[float]) -> float:
    """该币每 bar 的平均收益（算术，与逐笔口径一致）。"""
    if len(closes) < 3:
        return 0.0
    rs = [closes[k] / closes[k - 1] - 1.0 for k in range(1, len(closes))]
    return sum(rs) / len(rs)


def audit(tf: str) -> list[dict]:
    rows = load_tf(tf)
    cache: dict[str, float] = {}
    out = []
    for r in rows:
        if r.get("error") or not r.get("n_trades"):
            continue
        sym = r["symbol"]
        if sym not in cache:
            cache[sym] = bh_per_bar(read_closes(tf, sym))
        bh = cache[sym]
        n = r["n_trades"]
        exp = r.get("exposure_pct")
        bars = r.get("n_bars")
        nets = r.get("net_pcts") or []
        if exp is None or not bars or len(nets) != n:
            continue
        avg_hold = exp / 100.0 * bars / n
        bh_equiv = bh * avg_hold * 100
        excess = [x - bh_equiv for x in nets]
        r2 = EV.evaluate_net_pnl(excess)
        # 同时算「原始净收益」的 CI，用来复现 P0-B 的 PASS 层。
        # **不能拿超额 CI 冒充它**：两者问的是不同问题，
        # 混在一起会让读者以为 P0-B 的 2 个 PASS 消失了。
        r_net = EV.evaluate_net_pnl(nets)
        out.append({
            "tf": tf, "card": r["card"], "symbol": sym,
            "n": n, "avg_hold_bars": round(avg_hold, 2),
            "net_mean_pct": round(r["net_expectancy"], 4),
            "bh_equiv_pct": round(bh_equiv, 4),
            "excess_mean_pct": round(sum(excess) / n, 4),
            "net_ci": [round(r_net.ci_lo, 4), round(r_net.ci_hi, 4)],
            "verdict_net": r_net.verdict()[0].value,
            "excess_ci": [round(r2.ci_lo, 4), round(r2.ci_hi, 4)],
            # **`evaluate_net_pnl` 没有 p_value 属性。**
            # 之前写 `hasattr(r2,"p_value")` 拿到的全是 None，
            # 于是 pv 列表为空、BH 空跑返回 0 —— 报告里会显示
            # 「BH 存活 0」但那个 0 什么都没算过。
            # 改用 bootstrap_p_value 显式算单边 p。
            "excess_p": round(EV.bootstrap_p_value(excess), 6),
            "verdict_excess": r2.verdict()[0].value,
        })
    return out


def main() -> int:
    all_rows = []
    for tf in TIMEFRAMES:
        all_rows.extend(audit(tf))

    print("=" * 94)
    print("30 张卡：三层判据并列（4h / 1h / 15m）")
    print("=" * 94)
    print(f"{'周期':<6}{'可比配置':>9}{'均值正':>8}{'CI下界正':>10}"
          f"{'超额CI下界正':>14}{'超额BH存活':>12}")
    print("-" * 94)

    summary = {}
    for tf in TIMEFRAMES:
        rs = [x for x in all_rows if x["tf"] == tf]
        if not rs:
            continue
        m_pos = sum(1 for x in rs if x["net_mean_pct"] > 0)
        # P0-B 那层：原始净收益的 CI 下界 > 0
        ci_pos = sum(1 for x in rs if x["net_ci"][0] > 0)
        # 严格用超额原判据：净期望 CI 下界 > 0
        ex_pos = sum(1 for x in rs if x["excess_ci"][0] > 0)
        pv = [x["excess_p"] for x in rs if x["excess_p"] is not None]
        if pv:
            rejected, cut = EV.benjamini_hochberg(pv, fdr=0.05)
            n_bh = sum(rejected)
        else:
            n_bh, cut = 0, 0.0
        print(f"{tf:<6}{len(rs):>9}{m_pos:>8}{ci_pos:>10}{ex_pos:>14}{n_bh:>12}")
        summary[tf] = {"n": len(rs), "mean_pos": m_pos,
                       "excess_ci_pos": ex_pos, "bh": n_bh,
                       "bh_cutoff": round(cut, 6)}
    print()

    # 超额层存活的配置——这是唯一值得单独列出来的
    winners = [x for x in all_rows if x["excess_ci"][0] > 0]
    print(f"超额 CI 下界 > 0 的配置：{len(winners)} 个")
    if winners:
        print(f"{'周期':<6}{'卡':<6}{'币':<10}{'n':>5}{'净均值%':>10}"
              f"{'持有等价%':>11}{'超额%':>9}{'超额CI':>20}")
        for x in sorted(winners, key=lambda y: -y["excess_mean_pct"])[:20]:
            ci = f"[{x['excess_ci'][0]:+.3f},{x['excess_ci'][1]:+.3f}]"
            print(f"{x['tf']:<6}{x['card']:<6}{x['symbol']:<10}{x['n']:>5}"
                  f"{x['net_mean_pct']:>+10.3f}{x['bh_equiv_pct']:>+11.3f}"
                  f"{x['excess_mean_pct']:>+9.3f}{ci:>20}")
    else:
        print("  → **一张卡都没有：扣掉同期限持有之后，没有任何卡留下超额。**")
    print()

    # 按卡汇总：30 张卡里有几张在任何周期/币上跑出超额
    by_card: dict[str, list[dict]] = defaultdict(list)
    for x in all_rows:
        by_card[x["card"]].append(x)
    print("按卡汇总（每张卡在所有周期×币上的表现）：")
    print(f"{'卡':<6}{'配置':>6}{'均值正':>8}{'超额正':>8}{'最好超额%':>11}")
    print("-" * 94)
    live = []
    for card in sorted(by_card):
        rs = by_card[card]
        m_pos = sum(1 for x in rs if x["net_mean_pct"] > 0)
        e_pos = sum(1 for x in rs if x["excess_mean_pct"] > 0)
        best = max(x["excess_mean_pct"] for x in rs)
        print(f"{card:<6}{len(rs):>6}{m_pos:>8}{e_pos:>8}{best:>+11.3f}")
        if e_pos > 0:
            live.append((card, e_pos, len(rs), best))
    print()
    print(f"有多数配置跑出正超额的卡：{len(live)}/30")
    if live:
        for card, e, n, best in sorted(live, key=lambda t: -t[1])[:8]:
            print(f"  {card}: {e}/{n} 为正，最好 {best:+.3f}%")
    print()

    dest = OUT / "beta_audit.json"
    dest.write_text(json.dumps({"summary": summary, "rows": all_rows},
                               ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())