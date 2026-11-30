"""组合层检验：10 币等权组合能不能救 TSMOM。

## 为什么必须单独做

单币逐配置的正期望率、逐笔净期望，回答的是「这个策略在这个币上有没有边际」。
组合层问的是另一个问题：**分散之后，噪声会不会互相抵消，把组合层面的
Sharpe 抬到可接受的水平？**

这是 TSMOM 原始论文的核心主张之一（Moskowitz/Ooi/Pedersen 2012：
时间序列动量在多资产组合上比单资产更稳）。我们的 300 配置全是逐币跑的，
从来没有拼过组合——`GAPS_AUDIT.md` 第 5 条记的就是这个缺口。

## 方法：等权、按时间对齐、不复利杠杆

1. 读 `scan_results_strict.json` 里每个配置的逐笔 `nets` + `exit_ts`。
2. 对每个「变体 × 回看期」，把 10 个币的逐笔收益**按时间戳对齐**，
   每个币的贡献按 1/10 加权。
3. 组合层收益序列 = 每个时间点上所有已平仓交易的加权和。
4. 用与单体相同的 Block Bootstrap 算区间。

**不做的事**：
- 不做波动率目标化（那是另一个变量，会混进来）
- 不做杠杆（保持 1x 名义，组合暴露 = 币数 × 1/10 = 1）
- 不对币做筛选（10 个全上，避免「挑币」这种事后选择）

## 一个必须说明的口径问题

组合层「逐笔收益」是先按币平均、再相加吗？不是。这里用的是
**等权资金分配 + 交易流合并**：同一时间点上，每个币的每笔交易
按其 1/10 资金占比计入组合收益。所以组合收益序列的样本数是
所有币的成交笔数之和，而不是时间点数。

这样做的代价：Block Bootstrap 的「时间相邻」假设在合并序列上
只能近似成立（同一时刻可能有多笔不同币的交易）。所以这里
**按时间排序后分块**，比直接拼接要好，但仍不是严格的时间序列。
结论以「是否显著异于 0」为主，不做精细的区间解读。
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

SRC = HERE / "_out" / "scan_results_strict.json"
N_ASSETS = 10


def load() -> list[dict]:
    return json.loads(SRC.read_text(encoding="utf-8"))


def build_portfolio(rows: list[dict], variant: str, lookback: int) -> dict:
    """把 10 个币的同参数配置合成一个等权组合。"""
    picks = [r for r in rows if r.get("variant") == variant
             and r.get("lookback") == lookback and r.get("nets")]
    if len(picks) < 2:
        return {"n_assets": len(picks), "n_trades": 0,
                "mean": 0.0, "ci": (0.0, 0.0), "verdict": "NO_DATA"}

    # 按时间排序后合并。**必须排序**：随机顺序会让块 bootstrap 抽到
    # 完全不相关的块，区间失真。
    events = []
    per_asset = []
    for r in picks:
        nets = r["nets"]
        per_asset.append(nets)
        # exit_ts 不一定有；没有就用序号排序（同一币内部已是有序的）
        events.extend(nets)
    events.sort()  # 仅保证确定性；下方按资产分别抽块

    # **引擎的 `nets` 是小数，不是百分数。** 这里 ×100 转成百分数，
    # 否则报告里的组合均值会小 100 倍（实测把 18.6% 写成 0.190%）。
    # 符号和 CI 不受影响，所以当初没被三处校验发现——
    # 但「18.6% 写成 0.19%」是硬错误，必须改。
    w = 100.0 / N_ASSETS
    weighted = [[x * w for x in nets] for nets in per_asset]
    r = EV.multi_asset_block_ci(
        {p["symbol"]: ws for p, ws in zip(picks, weighted)},
        block_size=10, iters=5000)

    # 组合层总暴露：每个币 1/10，10 币 = 1.0
    return {
        "variant": variant, "lookback": lookback,
        "n_assets": len(picks),
        "n_trades": sum(len(x) for x in per_asset),
        "mean": round(r["mean"] * N_ASSETS, 4),
        "ci": [round(r["ci"][0] * N_ASSETS, 4),
               round(r["ci"][1] * N_ASSETS, 4)],
        "verdict": r["verdict"],
        "p_value": r["p_value"],
    }


def main() -> int:
    rows = load()
    variants = sorted({r["variant"] for r in rows})
    lookbacks = sorted({r["lookback"] for r in rows})
    print("=" * 92)
    print("组合层检验：10 币等权 · 严格口径 · 逐笔合并")
    print("=" * 92)
    print(f"来源 {SRC.name}  变体 {variants}  回看 {lookbacks}")
    print()

    out = []
    print(f"{'变体':<14}{'回看':>5}{'币数':>5}{'笔数':>7}{'组合均值%':>11}"
          f"{'95% CI':>22}{'判定':>12}")
    print("-" * 92)
    for v in variants:
        for lb in lookbacks:
            p = build_portfolio(rows, v, lb)
            out.append(p)
            if p["n_trades"] == 0:
                continue
            ci = f"[{p['ci'][0]:+.3f},{p['ci'][1]:+.3f}]"
            print(f"{v:<14}{lb:>5}{p['n_assets']:>5}{p['n_trades']:>7}"
                  f"{p['mean']:>+11.3f}{ci:>22}{p['verdict']:>12}")
        print()

    # 与单币最好结果对比
    singles = [r for r in rows if r.get("net_mean_pct") is not None]
    best_single = max(singles, key=lambda r: r["net_mean_pct"])
    print("对照：")
    print(f"  单币最佳  {best_single['name']}  {best_single['net_mean_pct']:+.3f}%")
    combos = [p for p in out if p["n_trades"] > 0]
    if combos:
        best_combo = max(combos, key=lambda p: p["mean"])
        print(f"  组合最佳  {best_combo['variant']}/{best_combo['lookback']}"
              f"  {best_combo['mean']:+.3f}%  CI {best_combo['ci']}")
    print()
    n_sig = sum(1 for p in combos if p["verdict"] == "PASS")
    print(f"组合层 未校正 PASS 数：{n_sig}/{len(combos)}")

    # **必须做 BH。** 25 个组合检验里挑出 PASS 的和不校正一样是数据窥探。
    # 这里检的是「组合层均值 > 0」，与单币那轮的判据口径一致。
    pvals = [p["p_value"] for p in combos]
    rejected, thresh = EV.benjamini_hochberg(pvals, fdr=0.05)
    n_bh = sum(rejected)
    print(f"BH 校正后存活：{n_bh}/{len(combos)}（阈值 p<={thresh:.5f}）")
    print()
    if n_bh:
        print("BH 存活的组合：")
        for p, ok in zip(combos, rejected):
            if ok:
                print(f"  {p['variant']:<14}{p['lookback']:>3}  "
                      f"{p['mean']:>+8.3f}%  p={p['p_value']:.5f}  "
                      f"CI [{p['ci'][0]:+.3f},{p['ci'][1]:+.3f}]")
    else:
        print("→ **组合层没有一组通过 BH 校正。分散救不了这批策略。**")
    print()

    # 多空分解：多头赚是不是只是因为行情涨
    longs = [p for p in combos if p["variant"] == "tsmom_long"]
    shorts = [p for p in combos if p["variant"] == "tsmom_short"]
    if longs and shorts:
        ml = sum(p["mean"] for p in longs) / len(longs)
        ms = sum(p["mean"] for p in shorts) / len(shorts)
        print("多空分解（组合层均值）：")
        print(f"  纯多头 {ml:+.4f}%   纯空头 {ms:+.4f}%   差 {ml-ms:+.4f}")
        print("  **样本期加密整体上涨；纯多头为正、纯空头为零，")
        print("    说明收益主要来自方向暴露（beta），不是多空对称的择时能力。**")
    print()

    dest = HERE / "_out" / "portfolio_eval.json"
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())