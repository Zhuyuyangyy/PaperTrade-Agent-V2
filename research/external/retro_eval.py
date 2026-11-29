"""用已有的 30 卡回测汇总数据，按**新判据**重跑一遍评估。

## 为什么现在只能做「近似」

`runner.py` 当时只存了汇总（n_trades / win_rate / avg_win / avg_loss / ...），
**没有存逐笔收益序列**。于是现在拿不到真实的 bootstrap 区间——
这是本轮自己造成的疏漏，必须写在这里而不是绕过去。
已给 `runner.py` 加 `--save-trades`，但要重跑才能拿到。

能做到的是**矩匹配近似**：用 (p, avg_win, avg_loss) 重建一个
两点的收益分布，再对它 bootstrap。

## 近似靠不靠得住：实测了，不靠得住

拿 S03 SOL 两个配置做了真实 vs 近似的直接对比：

| 配置 | n | 真实 95% CI | 近似 95% CI | 近似宽度 |
|---|---|---|---|---|
| entry_at=edge | 374 | [+0.304, +2.575] | [+0.457, +2.382] | **0.85×** |
| entry_at=mid | 388 | [−0.271, +1.296] | [−0.142, +1.117] | **0.80×** |

两个结论：

1. **近似区间系统性偏窄**（只有真实宽度的 80–85%），因为两点分布
   抹掉了赢单的右偏厚尾——真实策略里少数大赢单拉长了上界。
2. **偏窄的方向是「更容易 PASS」**，也就是说近似口径**偏向宽松**，
   会高估策略。用例里两个判定恰好一致，但那是运气，不是保证：
   一个真实区间 [−0.05, +1.2] 的策略会被近似判成 PASS。

所以本脚本的结论只能用于**排序与初筛**，**不能作为裁决**。
最终裁决必须用 `runner.py --save-trades` 重跑后算真实区间。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import evidence as EV     # noqa: E402

OUT = ROOT / "research" / "cards" / "_out"


def load(tf: str) -> list[dict]:
    p = OUT / f"cards_{tf}.json"
    if not p.exists():
        return []
    return json.loads(p.read_text(encoding="utf-8"))["results"]


def approx_samples(row: dict) -> list[float]:
    """用 (p, avg_win, avg_loss) 重建两点分布。

    **这是近似，不是真实逐笔数据。** 区间偏窄 15–20%，偏向宽松。
    """
    n = int(row.get("n_trades") or 0)
    if n <= 0:
        return []
    p = row["win_rate"] / 100
    nw = int(round(n * p))
    samples = [row["avg_win"]] * nw + [row["avg_loss"]] * (n - nw)
    return samples


def samples_for(row: dict) -> tuple[list[float], bool]:
    """优先用真实逐笔数据；没有才退回近似。

    返回 `(样本, 是否真实)`。**这个布尔值必须传递到输出**，
    否则报告里分不清哪条结论是硬的、哪条是估的。
    """
    if row.get("net_pcts"):
        return list(row["net_pcts"]), True
    return approx_samples(row), False


def evaluate(tf: str) -> list[dict]:
    rows = load(tf)
    out = []
    for row in rows:
        if not row.get("n_trades"):
            continue
        gens, is_real = samples_for(row)
        if not gens:
            continue
        res = EV.evaluate_net_pnl(gens)
        v, why = res.verdict()
        p = EV.bootstrap_p_value(gens) if res.n >= EV.MIN_TRADES else 1.0
        out.append({
            "card": row["card"], "symbol": row["symbol"],
            "params": row.get("params", {}),
            "n_trades": row["n_trades"],
            "net_expectancy": round(row["net_expectancy"], 4),
            "ci_lo": round(res.ci_lo, 4), "ci_hi": round(res.ci_hi, 4),
            "p_value": round(p, 6),
            "verdict": v.value, "reason": why,
            "data": "REAL" if is_real else "APPROX",
        })
    return out


def summarize(tf: str, rows: list[dict]) -> dict:
    """分三层统计，**不再把「区间下界为正」和「通过」混成一件事**。

    上一版这里有个口径错误：`ci_lower_positive` 数的是 `ci_lo > 0` 的行，
    但其中一行是 n=23（S13 ETH），样本量远低于 MIN_TRADES=100，
    判定其实是 INSUFFICIENT。于是摘要说「区间下界正 3 个」，
    而 PASS 只有 2 个，两个数字对不上。

    正确的关系是三层包含：

        均值 > 0                    ← 老口径，只看点估计
          ⊃ 区间下界 > 0            ← 加了「可信度」
              ⊃ PASS (且 n≥100)     ← 再加「样本量够」

    只报中间那层会虚高，只报最外层会看不出「有几个是差在样本量上」。
    所以三层都列，并单独说明差在哪。
    """
    from collections import Counter
    c = Counter(r["verdict"] for r in rows)
    real = [r for r in rows if r["data"] == "REAL"]
    mean_pos = [r for r in rows if r["net_expectancy"] > 0]
    ci_pos = [r for r in rows if r["ci_lo"] > 0]
    passed = [r for r in rows if r["verdict"] == "PASS"]
    ci_pos_but_thin = [r for r in ci_pos if r["verdict"] != "PASS"]
    return {
        "tf": tf, "n": len(rows),
        "n_real": len(real), "n_approx": len(rows) - len(real),
        "verdicts": dict(c),
        "mean_positive": len(mean_pos),
        "ci_lower_positive": len(ci_pos),
        "passed": len(passed),
        "ci_pos_but_thin": [
            {"card": r["card"], "symbol": r["symbol"], "n": r["n_trades"],
             "ci_lo": r["ci_lo"], "verdict": r["verdict"]}
            for r in ci_pos_but_thin
        ],
        "shrinkage": (
            f"均值正 {len(mean_pos)} → 区间下界正 {len(ci_pos)}"
            f"（其中 {len(ci_pos) - len(passed)} 个样本量不足，不计通过）"
            f" → PASS {len(passed)}" if mean_pos else ""),
        "mt": EV.multiple_testing_note(len(real)),
        "bh_survivors": [],
    }


def apply_bh(rows: list[dict], fdr: float = 0.05) -> dict:
    """对样本量达标的那批做 BH 校正，看还剩几个。

    **为什么要单独做这一步**：`verdict() == PASS` 用的是单条策略的
    95% 区间，完全没有考虑「我一共看了 132 个配置」。132 次里
    挑最好的，等于给自己发了一张伪造的显著性证书。

    这里只对 n ≥ MIN_TRADES 的配置做校正——样本量不足的本来
    就不该进检验，把它们算进检验总数会无谓地抬高门槛。
    """
    tested = [r for r in rows if r["n_trades"] >= EV.MIN_TRADES]
    if not tested:
        return {"tested": 0, "survivors": [], "cutoff": 0.0, "fdr": fdr}
    ps = [r["p_value"] for r in tested]
    flags, cutoff = EV.benjamini_hochberg(ps, fdr=fdr)
    survivors = [r for r, ok in zip(tested, flags) if ok]
    return {
        "tested": len(tested), "fdr": fdr, "cutoff": round(cutoff, 6),
        "survivors": [{"card": r["card"], "symbol": r["symbol"],
                       "n": r["n_trades"], "ci_lo": r["ci_lo"],
                       "p_value": r["p_value"], "data": r["data"]}
                      for r in sorted(survivors, key=lambda x: x["p_value"])],
        "mt": EV.multiple_testing_note(len(tested)),
    }


def main() -> int:
    print("=" * 84)
    print("按新判据（净期望 bootstrap 区间下界 > 0）重评已有回测")
    print("=" * 84)
    print()
    all_summ = []
    all_rows: dict[str, list[dict]] = {}
    for tf in ("4h", "1h", "15m"):
        rows = evaluate(tf)
        if not rows:
            continue
        all_rows[tf] = rows
        s = summarize(tf, rows)
        all_summ.append(s)
        tag = "实测逐笔" if s["n_real"] else "近似（两点分布）"
        print(f"[{tf}] 有成交配置 {s['n']}  口径：{tag}")
        print(f"  判定：{s['verdicts']}")
        print(f"  {s['shrinkage']}")
        print()
        passed = [r for r in rows if r["verdict"] == "PASS"]
        if passed:
            print(f"  PASS（区间下界 > 0 且 n ≥ {EV.MIN_TRADES}，{len(passed)} 个）：")
            for r in sorted(passed, key=lambda x: -x["ci_lo"])[:8]:
                print(f"    {r['card']:<4}{r['symbol']:<9}n={r['n_trades']:>5}  "
                      f"净{r['net_expectancy']:>+7.3f}%  "
                      f"CI[{r['ci_lo']:>+6.3f},{r['ci_hi']:>+6.3f}]  "
                      f"{r['data']}")
        else:
            print("  PASS：**0 个**")
        thin = s["ci_pos_but_thin"]
        if thin:
            print(f"  另 {len(thin)} 个区间下界为正但样本量不足，"
                  f"**只能记为待观察，不算通过**：")
            for r in thin:
                print(f"    {r['card']:<4}{r['symbol']:<9}n={r['n']:>5}  "
                      f"CI下界{r['ci_lo']:>+6.3f}  → {r['verdict']}")
        print()

        bh = apply_bh(rows)
        s["bh"] = bh
        if bh["tested"]:
            exp = bh["mt"]["expected_false_positives"]
            print(f"  多重检验（BH, FDR={bh['fdr']:.0%}，"
                  f"参与 {bh['tested']} 个）：存活 {len(bh['survivors'])} 个"
                  f"  | 纯随机预期假阳性 {exp:.1f} 个")
            if bh["survivors"]:
                for r in bh["survivors"][:6]:
                    print(f"    {r['card']:<4}{r['symbol']:<9}n={r['n']:>5}  "
                          f"p={r['p_value']:<9.5f}CI下界{r['ci_lo']:>+7.3f}  "
                          f"{r['data']}")
            else:
                print("    → **0 个存活。这批优势与噪音无法区分。**")
        print()

    print("=" * 84)
    print("对照：三层判据的逐层缩水")
    print("=" * 84)
    print(f"{'周期':<8}{'均值>0':>10}{'CI下界>0':>12}{'PASS':>8}{'缩水':>8}")
    print("-" * 84)
    for s in all_summ:
        print(f"{s['tf']:<8}{s['mean_positive']:>10}"
              f"{s['ci_lower_positive']:>12}{s['passed']:>8}"
              f"{s['mean_positive'] - s['passed']:>8}")
    print()
    print("三层是包含关系：")
    print("  均值 > 0            只看点估计，最容易虚高")
    print("  ⊃ 区间下界 > 0      加了「这个均值有多可信」")
    print("  ⊃ PASS              再加「样本量是否 ≥ %d」" % EV.MIN_TRADES)
    print()
    print("说明：被剔除的不是「策略变差了」，是「原来就没证据」——")
    print("      均值正但区间跨 0，等于无法区别于零假设。")
    print()

    # ---- 卡片级汇总：不许挑参数 ----
    card_level = report_card_level(all_rows)
    print("=" * 84)
    print("卡片级汇总：同一张卡的所有参数配置都通过才算通过")
    print("=" * 84)
    print(f"{'周期':<8}{'卡片×币':>10}{'配置PASS':>11}{'卡片PASS':>11}"
          f"{'挑参数可多报':>14}")
    print("-" * 84)
    for tf, cs in card_level.items():
        print(f"{tf:<8}{cs['n_cards']:>10}{cs['config_pass']:>11}"
              f"{cs['card_pass']:>11}{cs['cherry_pick_gain']:>14}")
    print()
    for tf, cs in card_level.items():
        if cs["partial_cards"]:
            print(f"  [{tf}] 部分配置通过的卡（挑最好的参数就能报成 PASS）：")
            for r in cs["partial_cards"]:
                print(f"    {r['card']:<4}{r['symbol']:<9}"
                      f"{r['n_pass_configs']}/{r['n_configs']} 个配置通过  "
                      f"CI下界 {r['ci_lo_worst']:+.3f}~{r['ci_lo_best']:+.3f}")
            print()
    print("  **「挑参数可多报」这一列不是成绩，是虚高的量。**")
    print("  配置层 PASS 数减去卡片层 PASS 数，差多少就是 cherry-pick")
    print("  能凭空造出多少个「有效策略」。")

    dest = OUT / "retro_eval.json"
    dest.write_text(json.dumps(
        {"by_timeframe": all_summ, "card_level": card_level},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n写入 {dest}")
    return 0



    raise SystemExit(main())


# ---------------------------------------------------------------------------
# 卡片级汇总：不许挑参数
# ---------------------------------------------------------------------------

def rollup_by_card(rows: list[dict]) -> list[dict]:
    """把同一张卡在同一币种上的多个参数配置合成一条记录。

    **为什么必须做这一步，而我们之前漏了：**

    30 张卡里有 14 张跑了两套参数（`registry.py` 的参数空间里
    有两个取值），所以「30 张卡」实际是 **44 个卡-配置组合 × 3 币
    = 132 个配置**。

    如果按「每张卡挑表现最好的那个配置」来汇报，就等于在卡片层面
    又做了一次选择——44 选 30，再从每卡的 1–2 个里挑大的。
    这是隐形的多重检验，比配置层的还要难察觉，因为最终报出来的
    数字只剩「30 行」，读者看不到下面筛过。

    这里的规则是**全配置通过才算通过**：

        卡片 PASS ⟺ 该卡该币的所有参数配置都 PASS

    这是最保守的合成方式。它会把「某个参数恰好撞对」的卡排除掉，
    而这正是我们要的——一个只在特定参数下有效的形态不是形态。

    另一种可选的合成是「把同卡多配置的逐笔合并成一个池子再评估」。
    那样样本量更大，但混合了不同参数的行为，统计对象变得不清晰。
    这里两种都不做，只做保守版，并把这个局限写出来。
    """
    from collections import defaultdict
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["card"], r["symbol"])].append(r)

    out = []
    for (card, sym), items in sorted(groups.items()):
        n_cfg = len(items)
        n_pass = sum(1 for x in items if x["verdict"] == "PASS")
        n_insuf = sum(1 for x in items if x["verdict"] == "INSUFFICIENT")
        worst_lo = min(x["ci_lo"] for x in items)
        best_lo = max(x["ci_lo"] for x in items)
        n_total = sum(x["n_trades"] for x in items)
        if n_pass == n_cfg:
            verdict = "PASS"
        elif n_insuf == n_cfg:
            verdict = "INSUFFICIENT"
        else:
            verdict = "FAIL"
        out.append({
            "card": card, "symbol": sym,
            "n_configs": n_cfg,
            "n_pass_configs": n_pass,
            "n_trades_total": n_total,
            "ci_lo_worst": round(worst_lo, 4),
            "ci_lo_best": round(best_lo, 4),
            "spread": round(best_lo - worst_lo, 4),
            "verdict": verdict,
            "data": items[0]["data"],
        })
    return out


def report_card_level(all_rows: dict[str, list[dict]]) -> dict:
    """按周期输出卡片级汇总，并给出「挑参数」会多报多少的量化。"""
    summary = {}
    for tf, rows in all_rows.items():
        rolled = rollup_by_card(rows)
        strat_pass = sum(1 for r in rolled if r["verdict"] == "PASS")
        cfg_pass = sum(1 for r in rows if r["verdict"] == "PASS")
        # 若有卡是「部分配置通过」，那就是「挑参数就能多报」的空间
        partial = [r for r in rolled
                   if 0 < r["n_pass_configs"] < r["n_configs"]]
        summary[tf] = {
            "n_cards": len(rolled),
            "card_pass": strat_pass,
            "config_pass": cfg_pass,
            "cherry_pick_gain": cfg_pass - strat_pass,
            "partial_cards": partial,
            "passing": [r for r in rolled if r["verdict"] == "PASS"],
            "insufficient": [r for r in rolled
                             if r["verdict"] == "INSUFFICIENT"],
        }
    return summary


if __name__ == "__main__":
    raise SystemExit(main())
