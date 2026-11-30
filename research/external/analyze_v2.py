"""v2 结果分析：专门回答「做空修复是否改变了结论」。

`llm_bench_v2.py` 的输出只给了每组的整体区间。这里补三件它没做的事：

1. **v1 vs v2 决策行为对比**：做空次数、选卡方向、ABSTAIN 率。
2. **Block Bootstrap**：三币相关性 0.85+，简单 bootstrap 区间偏窄。
3. **分币结论**：合并三币会因相关性虚高样本量，必须分别看。

不联网，只读 `llm_bench_v2.json` 和 `llm_bench.json`。
"""

from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CARDS_DIR = HERE.parent / "cards"
OUT = CARDS_DIR / "_out"
sys.path.insert(0, str(HERE))

import evidence as EV     # noqa: E402


def load() -> tuple[dict, dict]:
    v1 = json.loads((OUT / "llm_bench.json").read_text(encoding="utf-8"))
    p2 = OUT / "llm_bench_v2.json"
    if not p2.exists():
        raise SystemExit("v2 尚未跑完，缺 llm_bench_v2.json")
    v2 = json.loads(p2.read_text(encoding="utf-8"))
    return v1, v2


def behavior(v1: dict, v2: dict) -> dict:
    print("=" * 92)
    print("1. 决策行为：v1 vs v2（做空缺陷是否修好）")
    print("=" * 92)
    print(f"{'组':<5}{'版本':<6}{'决策':>6}{'LONG':>7}{'SHORT':>7}"
          f"{'ABSTAIN':>9}{'空头率':>9}")
    print("-" * 92)
    out = {}
    for g in "BCD":
        for tag, d in (("v1", v1), ("v2", v2)):
            if tag == "v1":
                recs = d["arms"][g]["plans"]
            else:
                recs = d["arms"][g]["recs"]
            c = collections.Counter(r["action"] for r in recs)
            trade = c["LONG"] + c["SHORT"]
            short_rate = c["SHORT"] / trade * 100 if trade else 0.0
            print(f"{g:<5}{tag:<6}{len(recs):>6}{c['LONG']:>7}"
                  f"{c['SHORT']:>7}{c['ABSTAIN']:>9}{short_rate:>8.1f}%")
            out[f"{g}_{tag}"] = {"long": c["LONG"], "short": c["SHORT"],
                                  "abstain": c["ABSTAIN"],
                                  "short_rate": round(short_rate, 1)}
    print()
    v1_total = sum(out[f"{g}_v1"]["short"] for g in "BCD")
    v2_total = sum(out[f"{g}_v2"]["short"] for g in "BCD")
    print(f"v1 三组 SHORT 合计 {v1_total} 次，v2 合计 {v2_total} 次")
    if v2_total > v1_total:
        print("→ **做空缺陷已修复**。现在测的才是「选择不同方法」。")
    else:
        print("→ **做空缺陷仍存在**，v2 没有改变模型行为。")
    print()

    print("v2 选卡分布（看是否还集中在 S22）：")
    cats = v2.get("cards_direction", {})
    for g in "CD":
        recs = v2["arms"][g]["recs"]
        cards = collections.Counter(r.get("card") for r in recs
                                    if r["action"] in ("LONG", "SHORT"))
        detail = []
        for card, n in cards.most_common(8):
            detail.append(f"{card}({cats.get(card, '?')})×{n}")
        print(f"  [{g}] " + "  ".join(detail))
    print()
    return out


def bootstrap(v2: dict) -> dict:
    print("=" * 92)
    print("2. 净期望区间：按币分别 Block Bootstrap（不拼接三币）")
    print("=" * 92)
    print(f"{'组':<5}{'笔数':>7}{'均值':>10}"
          f"{'简单CI':>20}{'块CI':>20}{'判定':>12}{'数据质量':>12}")
    print("-" * 92)
    out = {}
    for g in "ABCD":
        by_sym = v2["arms"][g]["by_symbol"]
        nets = [x for s in by_sym.values() for x in s["nets"]]
        if len(nets) < 10:
            print(f"{g:<5}{len(nets):>7}  样本太少，不做区间")
            continue
        # **按币分别抽块。** 三币首尾拼接会让块跨币边界，
        # 得到宽度比 0.7 的反常结果（见 evidence.multi_asset_block_ci 注释）。
        by_asset = {sym: s["nets"] for sym, s in by_sym.items()
                    if s["nets"]}
        r = EV.multi_asset_block_ci(by_asset, block_size=10, iters=5000)
        recs = v2["arms"][g]["recs"]
        err = sum(1 for x in recs if "ERROR" in x["status"])
        rate = err / len(recs) * 100 if recs else 0
        quality = "OK" if rate == 0 else (f"WARN {rate:.0f}% ERR"
                                          if rate < 10 else f"BAD {rate:.0f}% ERR")
        iid = f"[{r['iid_ci'][0]:+.3f},{r['iid_ci'][1]:+.3f}]"
        blk = f"[{r['ci'][0]:+.3f},{r['ci'][1]:+.3f}]"
        vd = "INSUFFICIENT" if len(nets) < EV.MIN_TRADES else r["verdict"]
        if rate >= 10:
            vd = "INVALID(API)"
        print(f"{g:<5}{len(nets):>7}{r['mean']:>+10.3f}{iid:>20}"
              f"{blk:>20}{vd:>12}{quality:>12}")
        out[g] = {**r, "n": len(nets), "verdict": vd,
                  "error_rate_pct": round(rate, 2),
                  "data_quality": quality}
    print()
    print("**判据**：n<100 → INSUFFICIENT；API 错误率 >=10% → INVALID(API)。")
    print("块 bootstrap 按币分别抽，保留各币内部时序相关性，不引入跨币假邻接。")
    print()
    return out


def per_symbol(v2: dict) -> dict:
    print("=" * 92)
    print("3. 分币结果（合并会因相关性虚高样本量）")
    print("=" * 92)
    print(f"{'币':<11}{'组':<4}{'笔数':>7}{'净期望':>10}{'胜率':>8}{'PF':>8}")
    print("-" * 92)
    out = {}
    for sym, s in v2["arms"]["A"]["by_symbol"].items():
        for g in "ABCD":
            d = v2["arms"][g]["by_symbol"].get(sym)
            if not d:
                continue
            print(f"{sym:<11}{g:<4}{d['n']:>7}{d['net']:>+10.3f}"
                  f"{(d['win'] if isinstance(d['win'], (int,float)) else 0):>7.1f}%"
                  f"{d['pf']:>8.2f}")
            out[f"{sym}_{g}"] = d
        print()
    return out


def main() -> int:
    v1, v2 = load()
    print(f"v1: {v1['n_bars']} 根 × {v1['symbols'] if 'symbols' in v1 else ['SOLUSDT']}")
    print(f"v2: {v2['symbols']} × {v2['n_bars']} 根，决策间隔 {v2['every']}")
    print(f"v2 API 调用 {v2['api_usage']['calls']}，缓存命中 {v2['cache_hits']}")
    print()
    b = behavior(v1, v2)
    bs = bootstrap(v2)
    ps = per_symbol(v2)

    dest = OUT / "v2_analysis.json"
    dest.write_text(json.dumps({"behavior": b, "bootstrap": bs,
                                "per_symbol": ps},
                               ensure_ascii=False, indent=1),
                    encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())