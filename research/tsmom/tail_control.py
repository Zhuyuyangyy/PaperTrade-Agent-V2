"""随机对照：持仓期分布对齐（GAPS_AUDIT 第 6 项）。

## 原来的对照哪里不对

`control.py` 的随机对照做法是：均匀随机入场 + **固定超时**
（取策略的中位持仓期）。这对齐了持仓期的**中心**，但没有对齐**分布**：

- 策略：持仓期由动量翻转决定，长短不一（尾部很长）
- 对照：每笔都持有同样的中位数根数

后果：策略的**平均持仓**可能明显长于中位数（右偏分布），
于是它拿到的 beta 暴露也更多。比较两者的 P&L 时，
「入场时机好不好」和「暴露多不多」混在一起，无法分离。

## 这里怎么修

从策略的真实成交里提取持仓期**经验分布**，然后对每个随机入场
从该分布中抽样一个持仓期。这样：

- 对照的平均持仓 = 策略的平均持仓（一阶矩对齐）
- 对照的持仓分布 = 策略的持仓分布（整个分布对齐）

剩下的唯一差别就是**入场时点**——这正是「择时有没有用」要测的东西。

## 为什么不用引擎跑

引擎的 `exit_signals` 是「bar 下标 → 理由」的全局映射，
一个 bar 只能有一个退出事件。要让每笔交易有各自的持仓期，
必须绕开 `exit_signals`。所以这里直接按引擎的成交约定复算：

- 入场：信号 bar 的**下一根开盘**（与引擎一致）
- 出场：「入场 bar + 持仓根数」的**开盘**（strict 口径，与引擎一致）
- 成本：双边手续费（与引擎一致）
- **不计资金费**：本对照用现货口径，现货无资金费

这是对照实验不是主结果，但它必须用与主结果相同的成交约定，
否则比出来的差异可能来自约定不同。三个约定逐条对齐，写在上面。
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(ROOT), str(ROOT / "research" / "external")):
    if p not in sys.path:
        sys.path.insert(0, p)

import signals as sg      # noqa: E402
import evidence as EV     # noqa: E402

OUT = HERE / "_out"
START = "2020-09-01"
END = "2026-11-26"
FEE_RATE = 0.0004
N_RANDOM = 400
SEED = 42


def strategy_holds(sym: str, variant: str, lookback: int,
                   candles: list[dict]) -> list[int] | None:
    """从信号 CSV 重建策略的真实持仓期分布。

    **为什么不用引擎的 fills**：`runs.worst_case.fills` 只是计数，
    没有逐笔 bars_held。没有逐笔数据就抽不出经验分布。

    **怎么重建**：entries/exits 都是「bar 时间戳 → 原因」。
    对每个入场，找它之后**第一个**出场，两者之间的 bar 数就是持仓期。
    tsmom_long 的 exits 比 entries 多一倍（底层信号多空都翻），
    所以不能按下标一一配对，必须按时间找后继。

    配对失败（找不到后继出场）的入场直接丢弃——那对应引擎里的
    open_signals，本来就不算成交。
    """
    meta = sg.build(sym, variant, lookback, offset_start=START,
                    offset_end=END)
    base = HERE
    ent = _read_sig(base / meta["entries_path"])
    exi = _read_sig(base / meta["exits_path"])
    if not ent or not exi:
        return None
    idx = {c["t"]: i for i, c in enumerate(candles)}
    ex_t = sorted(exi)
    holds = []
    for t_e in sorted(ent):
        i = idx.get(t_e)
        if i is None:
            continue
        # 第一个严格晚于入场的出场
        nxt = next((t for t in ex_t if t > t_e), None)
        if nxt is None:
            continue
        j = idx.get(nxt)
        if j is None or j <= i:
            continue
        holds.append(j - i)
    return holds or None


def _read_sig(path: Path) -> list[int]:
    """读信号 CSV 的第一列（时间戳毫秒）。"""
    if not path.is_file():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        next(fh, None)
        for line in fh:
            parts = line.strip().split(",")
            if parts and parts[0].isdigit():
                out.append(int(parts[0]))
    return out


def run_control(candles: list[dict], holds: list[int], side: str,
                rng: random.Random, n_target: int) -> list[float]:
    """随机入场 + 从 holds 分布抽样持仓期，**禁止持仓重叠**。

    ## 为什么必须禁止重叠

    第一版让 400 个随机入场各自独立结算，而持仓平均 13 根、
    样本 2278 根 → 平均同时有 2.3 个仓位在场。
    那等于给对照组上了 **2.3 倍杠杆**，收益和波动都被放大，
    和「同时只持一仓」的策略根本不是同一个东西。

    这里改成：按时间顺序尝试随机入场，如果该时点已有仓位
    就跳过，直到拿到 n_target 笔。与策略的「一次一仓」一致。

    ## 成交约定（与引擎逐条对齐）

    - 入场：信号 bar 的**下一根开盘**
    - 出场：「入场 bar + 持仓根数」的**开盘**（strict 口径）
    - 成本：双边手续费
    - 不计资金费（现货口径）
    """
    lo, hi = 1, len(candles) - 2
    if hi - lo < 20 or not holds:
        return []
    out: list[float] = []
    occupied_until = lo - 1
    # **按平均间隔推进，不要在整个剩余窗口里均匀取点。**
    #
    # 两种错误写法都试过：
    #   ① 全局随机 + 拒绝：`occupied_until` 是单调水位线，
    #      一旦抬高，它之前的所有时点永远被拒，实测 179 笔只出 7 笔。
    #   ② 剩余窗口内均匀取点：每笔平均消耗剩余的一半，
    #      指数衰减，2278 根只够 8 笔。
    #
    # 正确做法：想放 n 笔进 T 根，平均间隔就是 T/n。
    # 取 gap ~ U[0, 2·T/n]，期望间隔正好是 T/n，
    # 既保持随机性又能填满窗口（近似泊松到达的离散版）。
    span = max(1, hi - lo)
    # 每笔要吃掉「间隔 + 持仓」两段时间，所以
    #   平均间隔 = 总跨度 / 目标笔数 − 平均持仓
    # 不扣持仓会让笔数只有目标的 6 成（实测 112/179）。
    mean_hold = sum(holds) / len(holds)
    mean_gap = max(0, int(span / max(1, n_target) - mean_hold))
    while len(out) < n_target:
        i = occupied_until + 1 + rng.randint(0, 2 * mean_gap)
        if i >= hi - 1:
            break                         # 时间轴用完了
        hold = holds[rng.randrange(len(holds))]
        j = i + 1
        xi = j + max(1, hold)
        if xi >= len(candles):
            continue
        entry = candles[j]["o"]
        exit_p = candles[xi]["o"]
        if not entry or not exit_p:
            continue
        gross = (exit_p / entry - 1.0) if side == "long" else (1.0 - exit_p / entry)
        out.append(gross - FEE_RATE * 2)
        occupied_until = xi                  # 这笔占用的 bar 区间
    return out


def main() -> int:
    rows = json.loads((OUT / "scan_results_strict.json")
                      .read_text(encoding="utf-8"))
    # 挑策略里成交笔数够多、且方向明确的配置来做对照
    picks = []
    for r in rows:
        if r.get("error") or not r.get("fills"):
            continue
        if r.get("variant") not in ("tsmom_long", "tsmom_short"):
            continue
        if r["fills"] < 30:
            continue
        picks.append(r)
    # **不按成交量挑前 12 个。** 之前那样做等于只选 lookback=10
    # （成交最多），是隐性的选择偏差。全上都跑。
    picks.sort(key=lambda x: x["name"])

    print("=" * 94)
    print("随机对照：持仓期分布对齐（vs 固定中位数）")
    print("=" * 94)
    print(f"候选配置 {len(picks)} 个（纯多头/纯空头，成交 ≥30 笔）")
    print()

    rng = random.Random(SEED)
    cache: dict[str, list[dict]] = {}
    results = []
    print(f"{'配置':<26}{'n':>5}{'均持仓':>8}{'策略%':>9}{'对齐对照%':>11}{'差':>9}")
    print("-" * 94)
    for r in picks:
        sym = r["symbol"]
        if sym not in cache:
            cache[sym] = sg.read_candles(sg.DATA_DIR / f"{sym}.csv")
        candles = [c for c in cache[sym]
                   if START <= sg._fmt(c["t"]) <= END]
        if len(candles) < 100:
            continue
        n = r["fills"]
        holds = strategy_holds(sym, r["variant"], r["lookback"], candles)
        if not holds:
            continue
        if abs(len(holds) - n) > max(3, n * 0.1):
            # 重建的笔数与引擎成交数差太多，说明配对逻辑没对上，
            # 宁可跳过也不能拿错的分布去做对照。
            print(f"[跳过] {r['name']}: 重建 {len(holds)} 笔 vs 引擎 {n} 笔")
            continue
        side = "long" if r["variant"] == "tsmom_long" else "short"
        ctl = run_control(candles, holds, side, rng, n)
        if len(ctl) < 20:
            continue
        cm = sum(ctl) / len(ctl) * 100
        sm = r["net_mean_pct"]
        avg_hold = sum(holds) / len(holds)
        print(f"{r['name']:<26}{n:>5}{avg_hold:>8.1f}"
              f"{sm:>+9.3f}{cm:>+11.3f}{sm-cm:>+9.3f}")
        results.append({"name": r["name"], "n": n, "avg_hold": avg_hold,
                        "strategy_pct": sm, "control_pct": round(cm, 4),
                        "diff": round(sm - cm, 4),
                        "control_nets": [round(x, 6) for x in ctl]})
    print()

    if results:
        diffs = [x["diff"] for x in results]
        print(f"策略 − 对照：均值 {sum(diffs)/len(diffs):+.4f} 个百分点")
        print(f"策略更好的 {sum(1 for d in diffs if d > 0)}/{len(diffs)}")
        print()
        # 对差值做区间：用策略逐笔减对照逐笔不可配对（笔数不同），
        # 这里对两组各自 bootstrap 后比较均值（近似）。
        # 12 个配置的差值本身就是样本：对「均值差」做 bootstrap 区间。
        # 这检验的是「整体上策略是否优于同分布随机入场」，
        # 不是单个配置的显著性——单个配置笔数不足以判断。
        import random as _r
        rng2 = _r.Random(SEED)
        means = []
        for _ in range(5000):
            sample = [rng2.choice(diffs) for _ in diffs]
            means.append(sum(sample) / len(sample))
        means.sort()
        lo = means[int(0.025 * len(means))]
        hi = means[int(0.975 * len(means)) - 1]
        print(f"差值均值的 bootstrap 95% CI：[{lo:+.3f}, {hi:+.3f}]")
        if lo > 0:
            print("→ **显著优于同分布随机入场。**")
            print("  注意这与 beta 结论不冲突：跑赢随机入场 ≠ 跑赢一直持有。")
            print("  策略可能确实有入场选择性，但空仓期间放弃了 beta，")
            print("  净效果仍然比不上一直持有（见 ANALYSIS_ROUND2.md）。")
        elif hi < 0:
            print("→ 显著劣于同分布随机入场。")
        else:
            print("→ 跨 0，无法判断。")
        print()

    dest = OUT / "tail_control.json"
    dest.write_text(json.dumps({"picks": len(picks), "results": results,
                                "n_random": N_RANDOM, "seed": SEED},
                               ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())