"""样本外衰减：全样本看得好，是不是只是因为前面那段时间好。

## 这个模块要回答的问题

用户 P0-B 要求「哪些优势能够在样本外保留」。

`retro_eval.py` 已经告诉我们：132 个配置里，4h 只剩 2 个 PASS，
卡片层只剩 1 个（S22 SOL）。但**这 1 个的 +1.394% 是六年平均**。

六年平均的 +1.394% 可能是三种完全不同的东西：

    ① 每年都稳定赚 1.4%          → 真优势
    ② 前三年 +3%，后三年 −0.2%   → 优势已经消失，只是平均还在
    ③ 前三年 +2.4%，后三年 +0.4% → 衰减了但还没死

**这三种在「全样本净期望」这一个数字上完全无法区分。** 而它们的
实践含义天差地别：①可以上，②必须放弃，③要观察但不能下注。

所以这里做时间切分。切分规则必须是**先验的**，
不能「试了几种切法，挑一个能通过的」——那又是多重检验。

## 为什么用净收益序号切而不是用日历切

用序号切（前 50% / 后 50% 笔）假设交易均匀分布。真实情况是
交易在时间上成簇（趋势策略在趋势期连续开仓）。按日历切更真实，
但需要把每笔的出场时间传进来。

本模块两种都支持：
  · `split_by_index`     —— 只依赖收益序列，不需要时间戳
  · `split_by_time`      —— 需要 (exit_t, net_pct)，更真实

**默认用时间切分**，因为成簇效应会让序号切分把同一段行情
劈到两半里，虚高样本外表现。

## 衰减怎么算

    decay = (样本内均值 − 样本外均值) / 样本内均值

正值表示样本外更差。>80% 视为「基本是拟合产物」（这个阈值
在 `evidence.StrategyEvidence` 里已经用了，保持一致）。
**负值不一定是好事**：样本外比样本内还好，通常是样本太小，
不是策略变强了。
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import evidence as EV     # noqa: E402

DECAY_FAIL_PCT = 80.0
"""样本外衰减超过这个比例，视为「优势基本是样本内拟合产物」。

与 `evidence.StrategyEvidence.verdict()` 用的阈值一致。
两处不一致会让同一个策略在两个报告里得到不同结论。
"""

MIN_OOS_TRADES = 30
"""样本外段的最低笔数。

**刻意低于 `evidence.MIN_TRADES`（100）。**
理由：样本外段天然比全样本短，要求 100 笔会使绝大多数策略
无法做样本外评估。这里取 30 是「能看到方向」的最低要求，
并把结论标注为「方向性，不是裁决」。真正裁决仍靠全样本 + BH。
"""


def split_by_time(trades: list[tuple[int, float]],
                  oos_frac: float = 0.30) -> tuple[list[float], list[float]]:
    """按出场时间切分。入参 `[(exit_t_ms, net_pct), ...]`。

    **必须按时间切，不能按列表位置切。** 列表位置是「按出场顺序」，
    而趋势策略的交易是成簇的：一段趋势里连续开 20 笔，下一段
    震荡里一笔都没有。按位置切会把同一段行情劈成两半，
    样本内和样本外看到的是同一批行情，衰减自然算不出来。
    """
    if not trades:
        return [], []
    ordered = sorted(trades, key=lambda x: x[0])
    cut = int(len(ordered) * (1 - oos_frac))
    cut = max(1, min(len(ordered) - 1, cut))
    is_ = [p for _, p in ordered[:cut]]
    oos = [p for _, p in ordered[cut:]]
    return is_, oos


def split_by_index(nets: list[float],
                   oos_frac: float = 0.30) -> tuple[list[float], list[float]]:
    """按序号切分。仅在拿不到时间戳时使用，**结果偏乐观**。"""
    n = len(nets)
    if n < 4:
        return [], []
    cut = int(n * (1 - oos_frac))
    cut = max(1, min(n - 1, cut))
    return nets[:cut], nets[cut:]


def decay_pct(is_mean: float, oos_mean: float) -> float:
    """样本外相对样本内的衰减百分比。

    样本内均值为 0 或负时，这个比值没有意义，返回 nan。
    **不要让 nan 悄悄变成 0**——那会把「无法计算」显示成「没有衰减」。
    """
    if is_mean <= 0:
        return float("nan")
    return (is_mean - oos_mean) / is_mean * 100


def evaluate_oos(nets: list[float],
                 trades_with_time: list[tuple[int, float]] | None = None,
                 oos_frac: float = 0.30) -> dict:
    """一次完整的样本外评估。

    返回 dict，包含两段的净期望与区间、衰减比例、以及**一个明确的
    结论字段**。结论只有四种，刻意不做更细的划分：
        HOLDS       样本外仍为 PASS
        WEAKENS     样本外区间跨 0，但均值为正
        DIES        样本外均值为负
        UNKNOWN     样本外笔数不足 MIN_OOS_TRADES
    """
    if trades_with_time:
        is_, oos = split_by_time(trades_with_time, oos_frac)
        split_mode = "time"
    else:
        is_, oos = split_by_index(nets, oos_frac)
        split_mode = "index(偏乐观)"

    full = EV.evaluate_net_pnl(nets)
    r_is = EV.evaluate_net_pnl(is_)
    r_oos = EV.evaluate_net_pnl(oos)

    if r_oos.n < MIN_OOS_TRADES:
        verdict = "UNKNOWN"
        why = (f"样本外只有 {r_oos.n} 笔 < {MIN_OOS_TRADES}，"
               f"看不出方向")
    elif r_oos.ci_lo > 0:
        verdict = "HOLDS"
        why = f"样本外净期望 {r_oos.mean:+.3f}% 且区间下界为正"
    elif r_oos.mean > 0:
        verdict = "WEAKENS"
        why = (f"样本外净期望 {r_oos.mean:+.3f}% 仍为正，"
               f"但区间 [{r_oos.ci_lo:+.3f},{r_oos.ci_hi:+.3f}] 跨 0")
    else:
        verdict = "DIES"
        why = f"样本外净期望 {r_oos.mean:+.3f}%，优势已消失"

    return {
        "split_mode": split_mode,
        "oos_frac": oos_frac,
        "n_full": full.n, "mean_full": round(full.mean, 4),
        "ci_full": [round(full.ci_lo, 4), round(full.ci_hi, 4)],
        "n_is": r_is.n, "mean_is": round(r_is.mean, 4),
        "ci_is": [round(r_is.ci_lo, 4), round(r_is.ci_hi, 4)],
        "n_oos": r_oos.n, "mean_oos": round(r_oos.mean, 4),
        "ci_oos": [round(r_oos.ci_lo, 4), round(r_oos.ci_hi, 4)],
        "decay_pct": (round(decay_pct(r_is.mean, r_oos.mean), 1)
                      if r_is.n and r_oos.n else None),
        "decay_threshold_pct": DECAY_FAIL_PCT,
        "verdict": verdict, "why": why,
    }


def _load(tf: str = "4h") -> list[dict]:
    import json
    p = HERE.parents[0] / "cards" / "_out" / f"cards_{tf}.json"
    if not p.exists():
        return []
    return json.loads(p.read_text(encoding="utf-8"))["results"]


def main() -> int:
    print("=" * 80)
    print("样本外衰减：全样本的那个数字，是不是靠前半段撑起来的")
    print("=" * 80)
    print()
    print(f"切分：按出场时间，末 {30}% 为样本外；样本外 < {MIN_OOS_TRADES} 笔不判")
    print()

    rows = _load("4h")
    if not rows:
        print("没有 4h 回测产物，先跑 runner.py 4h --save-trades")
        return 1

    # 只对「全样本 PASS」的策略做样本外，其余没有意义
    import retro_eval as R
    evaluated = []
    for row in rows:
        if not row.get("net_pcts"):
            continue
        res = EV.evaluate_net_pnl(row["net_pcts"])
        v, _ = res.verdict()
        if v is EV.Verdict.PASS:
            evaluated.append((row, res))

    print(f"4h 全样本 PASS 的配置：{len(evaluated)} 个")
    print()
    if not evaluated:
        print("没有可做样本外的对象。")
        return 0

    print(f"{'卡':<5}{'币':<9}{'全样本':>9}{'样本内':>9}{'样本外':>9}"
          f"{'衰减':>9}  结论")
    print("-" * 80)
    outs = []
    for row, full in evaluated:
        # 有 exit_ts 就按时间切（正确做法），没有才退回序号切（偏乐观）。
        tw = None
        if row.get("exit_ts") and len(row["exit_ts"]) == len(row["net_pcts"]):
            tw = list(zip(row["exit_ts"], row["net_pcts"]))
        r = evaluate_oos(row["net_pcts"], trades_with_time=tw)
        outs.append({"card": row["card"], "symbol": row["symbol"],
                     "params": row.get("params", {}), **r})
        d = f"{r['decay_pct']:+.0f}%" if r["decay_pct"] is not None else "n/a"
        print(f"{row['card']:<5}{row['symbol']:<9}"
              f"{r['mean_full']:>+9.3f}{r['mean_is']:>+9.3f}"
              f"{r['mean_oos']:>+9.3f}{d:>9}  {r['verdict']}  "
              f"[切分:{r['split_mode']}]")
    print()
    for o in outs:
        print(f"  {o['card']} {o['symbol']}: {o['why']}")
        print(f"    样本内 n={o['n_is']} CI{o['ci_is']}  "
              f"样本外 n={o['n_oos']} CI{o['ci_oos']}")
    print()
    print("**读法**：衰减为正且很大，说明全样本的好看数字主要来自前半段。")
    print("          这不是「策略还能用但要小心」，是「这个数字本身不能作为依据」。")
    if any(o["split_mode"].startswith("index") for o in outs):
        print()
        print("**局限**：部分结果缺 exit_ts，退回了序号切分。序号切分")
        print("          会把成簇的同一段行情劈到两侧，结论**偏乐观**。")
        print("          补 `runner.py --save-trades`（已存 exit_ts）后重跑可消除。")

    import json
    dest = HERE.parents[0] / "cards" / "_out" / "oos_eval.json"
    dest.write_text(json.dumps(outs, ensure_ascii=False, indent=1),
                    encoding="utf-8")
    print(f"\n写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())