"""P1-A：出场机制五组消融。

## 为什么做这个

30 卡回测的诊断结论指向出场而非信号：

    4h 中位盈亏比 1.673  →  盈亏平衡需胜率 37.4%
    实测中位胜率 35.4%   →  只差 2.1 个百分点
    53.6% 的亏损笔以止损收场

而当前引擎的出场只有三种：硬止损、单一固定 target、max_hold 时间退出。
**这是整条链路上最粗糙的一环，也是唯一还没被排除的方向。**

## 五组怎么设

| 组 | 机制 | 它想解决什么 |
|---|---|---|
| baseline | 硬止损 + 固定 target + 时间退出 | — |
| partial | 到 R1 平一半，剩余移到 breakeven | 「到过 R1 又回撤」变亏损 |
| atr_trail | 盈利过 1R 后按 2×ATR 移动止损 | 固定 target 截断趋势 |
| structure_trail | 盈利过 1R 后按最近 swing 移动 | 同上，但用结构而非波动率 |
| time_decay | 过半持仓期后逐根收紧止损 | 时间维度完全没被利用 |

## 统计怎么做：配对，不是两组均值比大小

同一张卡、同一个币、同一套参数，只是换了出场机制——这两个结果是
**配对的**。直接比「五组的平均净期望」会把策略之间的巨大方差
（SOL 上 +1.4%，BTC 上 −0.3%）混进比较里，掩盖掉出场的真实作用。

正确做法：对每个配置算 `差值 = 变体 − 基线`，再对这个差值序列
做 bootstrap 区间。基线的策略间方差在做差时被消掉了。

**判据与主流程一致：差值的 95% 区间下界 > 0 才算这个出场机制更好。**
均值正但区间跨 0，只能记「未证实」。

## 参数先验固定，不调优

`partial_at_r=1.0`、`trail_atr_mult=2.0`、`trail_activate_r=1.0`……
全部取通行默认值，**先于看到结果固定**。理由：这五组一旦开始调参，
就会变成 5 个机制 × N 组参数的搜索，而我们已经吃过一次
「挑参数能凭空造出 PASS」的教训（S03 SOL 的 edge/mid 两版结论相反）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CARDS_DIR = HERE.parent / "cards"
for p in (str(CARDS_DIR), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import engine as E            # noqa: E402
import runner as R            # noqa: E402
import evidence as EV         # noqa: E402

DATA = CARDS_DIR / "data"
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


# 全部先验固定，不做任何调优
POLICIES = {
    "baseline": E.ExitPolicy(mode="fixed_target"),
    "partial": E.ExitPolicy(mode="partial", partial_at_r=1.0,
                            partial_frac=0.5),
    "atr_trail": E.ExitPolicy(mode="atr_trail", trail_atr_mult=2.0,
                              trail_activate_r=1.0),
    "structure_trail": E.ExitPolicy(mode="structure_trail",
                                    trail_activate_r=1.0,
                                    structure_lookback=10),
    "time_decay": E.ExitPolicy(mode="time_decay", decay_after_frac=0.5,
                               decay_tighten_atr=1.0),
}


def load_candles(sym: str, tf: str = "4h") -> list[dict]:
    return R.load(DATA / f"{sym}_{tf}.csv")


def run_variant(card: str, params: dict, candles: list[dict], sym: str,
                policy: E.ExitPolicy, max_hold: int,
                cache=None) -> dict | None:
    """跑一个 (卡, 参数, 出场机制) 组合。

    `cache` 必须复用：`Cache` 装的是与参数无关的结构索引，4h 单币建一次
    约 0.2 秒。600 次回测各建一次就是白花 2 分钟。
    **但信号函数每次必须新建**——它有 live/seen/armed 状态，
    跨轮复用会让第二轮的信号流完全变样。这一点写在 `runner.run_one` 的
    注释里，是踩过的坑。
    """
    factory, _, _ = R.CARDS[card]
    if factory is None:
        return None
    cache = cache if cache is not None else R.Cache(candles, left=5, right=5)
    made = factory(cache, params)
    fn = made[0] if isinstance(made, tuple) else made
    if fn is None:
        return None
    res = E.run(candles, card=card, symbol=sym, timeframe="4h",
                params=params, signal_fn=fn, bar_hours=4,
                max_hold_bars=max_hold, exit_policy=policy)
    return {
        "n": res.n_trades,
        "net": res.net_expectancy,
        "win": res.win_rate,
        "pf": res.profit_factor if res.profit_factor != float("inf") else 0.0,
        "nets": [t.net_pct for t in res.trades],
    }


def paired_stats(diffs: list[float], baseline_n: int) -> dict:
    """配对差值的 bootstrap 区间。"""
    r = EV.evaluate_net_pnl(diffs)
    # 配对差值本身已经是连续量，直接用同一套 bootstrap。
    # **但不能套 MIN_TRADES=100 的样本量门槛**：这里检验的是
    # 「配对差值」，每个配置贡献一个观测，配置数只有几十个。
    # 强行要求 100 会把所有结论打成 INSUFFICIENT，什么也学不到。
    if r.ci_lo > 0:
        verdict = "BETTER"
    elif r.ci_hi < 0:
        verdict = "WORSE"
    else:
        verdict = "UNPROVEN"
    return {
        "n_pairs": len(diffs),
        "mean_diff": round(r.mean, 4),
        "ci": [round(r.ci_lo, 4), round(r.ci_hi, 4)],
        "verdict": verdict,
        "median_diff": round(sorted(diffs)[len(diffs) // 2], 4) if diffs else 0.0,
        "n_improved": sum(1 for d in diffs if d > 0),
    }


def frozen_configs() -> list[tuple[str, dict, int, str]]:
    """从已冻结的 4h 回测产物里取配置清单。

    **不自己重新枚举参数空间。** 理由：这里的目的是「同一批配置换出场机制」，
    如果配置集合与 `cards_4h.json` 不一致，两组结果就不可比了。
    直接从产物里读，能保证三次实验（P0-B 基线 / P1-A 消融 / 未来的对照）
    跑的是同一个东西。

    返回 `[(card, params, max_hold, symbol), ...]`，每个是**一个回测单元**。
    """
    p = CARDS_DIR / "_out" / "cards_4h.json"
    rows = json.loads(p.read_text(encoding="utf-8"))["results"]
    out = []
    for r in rows:
        card = r["card"]
        if card not in R.CARDS:
            continue
        factory, _, max_hold = R.CARDS[card]
        if factory is None:
            continue
        if r.get("status") not in ("OK", "NO_TRADES"):
            continue
        out.append((card, r["params"], max_hold, r["symbol"]))
    return out


def main() -> int:
    print("=" * 92)
    print("P1-A 出场机制消融 · 4h · 配对检验（变体 − 基线，同配置同参数）")
    print("=" * 92)
    print()

    units = frozen_configs()
    print(f"配置单元 {len(units)} 个（来自 cards_4h.json，与 P0-B 基线同源）")
    print()

    candles = {s: load_candles(s) for s in SYMBOLS}
    caches = {s: R.Cache(candles[s], left=5, right=5) for s in SYMBOLS}
    results: dict[str, list[dict]] = {k: [] for k in POLICIES}

    total = len(units) * len(POLICIES)
    print(f"共 {total} 次回测，开始…")
    done = 0
    for card, params, max_hold, sym in units:
        for name, pol in POLICIES.items():
            out = run_variant(card, params, candles[sym], sym, pol,
                              max_hold, caches[sym])
            done += 1
            if out is None or out["n"] == 0:
                continue
            results[name].append({
                "card": card, "symbol": sym, "params": params, **out,
            })
        if done % 100 == 0:
            print(f"  {done}/{total}")
    print()

    # ---- 配对比较 ----
    base = {(r["card"], r["symbol"], json.dumps(r["params"], sort_keys=True)): r
            for r in results["baseline"]}
    summary = {}
    print("=" * 92)
    print("配对结果：净期望的变化（百分点/笔）")
    print("=" * 92)
    print(f"{'出场机制':<18}{'配对数':>7}{'均值差':>10}{'中位差':>10}"
          f"{'95% 区间':>24}{'改善数':>8}  结论")
    print("-" * 92)
    for name in POLICIES:
        if name == "baseline":
            continue
        diffs, pairs = [], []
        for r in results[name]:
            key = (r["card"], r["symbol"], json.dumps(r["params"], sort_keys=True))
            b = base.get(key)
            if not b:
                continue
            diffs.append(r["net"] - b["net"])
            pairs.append({"card": r["card"], "symbol": r["symbol"],
                          "base": round(b["net"], 3), "var": round(r["net"], 3),
                          "diff": round(r["net"] - b["net"], 3)})
        st = paired_stats(diffs, len(base))
        st["pairs"] = sorted(pairs, key=lambda x: -x["diff"])
        summary[name] = st
        print(f"{name:<18}{st['n_pairs']:>7}{st['mean_diff']:>+10.3f}"
              f"{st['median_diff']:>+10.3f}"
              f"   [{st['ci'][0]:>+7.3f},{st['ci'][1]:>+7.3f}]"
              f"{st['n_improved']:>8}  {st['verdict']}")
    print()
    print("判据：差值 95% 区间下界 > 0 才算更好；跨 0 记 UNPROVEN（未证实）。")
    print()

    # ---- 按机制看赢亏结构变化 ----
    print("=" * 92)
    print("赢亏结构：出场机制到底改变了什么")
    print("=" * 92)
    print(f"{'机制':<18}{'笔数':>8}{'胜率':>9}{'盈亏比':>9}"
          f"{'净期望':>10}{'盈亏平衡胜率':>14}")
    print("-" * 92)
    for name in POLICIES:
        rs = results[name]
        if not rs:
            continue
        n = sum(r["n"] for r in rs)
        win = sum(r["win"] * r["n"] for r in rs) / n
        nets = [x for r in rs for x in r["nets"]]
        wins = [x for x in nets if x > 0]
        losses = [x for x in nets if x <= 0]
        aw = sum(wins) / len(wins) if wins else 0
        al = abs(sum(losses) / len(losses)) if losses else 0
        pw = aw / al if al else 0
        be = 100 / (1 + pw) if pw else 0
        print(f"{name:<18}{n:>8}{win:>8.1f}%{pw:>9.3f}"
              f"{sum(nets) / len(nets):>+10.3f}{be:>13.1f}%")
    print()
    print("**「盈亏平衡胜率」是本表的关键列。** 它由盈亏比决定，与胜率一起")
    print("决定净期望。移动止损的典型效果是抬高盈亏比、同时压低胜率——")
    print("两者相抵之后是正是负，只有净期望能回答。")
    print()

    # ---- 逐配置明细：改善最大的和恶化最大的 ----
    for name in ("atr_trail", "partial"):
        st = summary.get(name)
        if not st or not st["pairs"]:
            continue
        print(f"--- {name}：改善最大的 5 个 ---")
        for p in st["pairs"][:5]:
            print(f"  {p['card']:<4}{p['symbol']:<9}"
                  f"{p['base']:>+8.3f} → {p['var']:>+8.3f}  ({p['diff']:>+7.3f})")
        print(f"--- {name}：恶化最大的 5 个 ---")
        for p in st["pairs"][-5:]:
            print(f"  {p['card']:<4}{p['symbol']:<9}"
                  f"{p['base']:>+8.3f} → {p['var']:>+8.3f}  ({p['diff']:>+7.3f})")
        print()

    dest = CARDS_DIR / "_out" / "p1a_exit.json"
    dest.write_text(json.dumps(
        {k: {kk: vv for kk, vv in v.items() if kk != "pairs"}
         for k, v in summary.items()},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())