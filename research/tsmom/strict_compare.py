"""新旧口径逐配置对照。

只读三个来源，不改任何结果文件：
- `_out/scan_results.json`             旧口径基线（原始）
- `_out_baseline/*.json`               旧口径逐配置引擎 JSON（重跑前备份）
- `_out/scan_results_strict.json`      strict 口径新结果

回答三个问题：
1. 退出前视修掉后，收益系统性下降多少？
2. 哪些配置的变化最大？
3. 用 trial ledger 的真实试验次数算 DSR，结论变了吗？
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(ROOT), str(ROOT / "research" / "external")):
    if p not in sys.path:
        sys.path.insert(0, p)

import evidence as EV                      # noqa: E402
from research.trial_ledger import TrialLedger   # noqa: E402

OLD = HERE / "_out" / "scan_results.json"
NEW = HERE / "_out" / "scan_results_strict.json"


def load() -> tuple[list[dict], list[dict]]:
    old = json.loads(OLD.read_text(encoding="utf-8"))
    new = json.loads(NEW.read_text(encoding="utf-8"))
    return old, new


def main() -> int:
    old, new = load()
    new_by = {r["name"]: r for r in new if not r.get("error")}
    print("=" * 92)
    print("TSMOM 新旧口径对照（旧=当根收盘成交，新=下一根开盘 + 强平）")
    print("=" * 92)
    print(f"旧配置 {len(old)}  新配置成功 {len(new_by)}  "
          f"失败 {sum(1 for r in new if r.get('error'))}")
    print()

    pairs = []
    for r in old:
        n = new_by.get(r["name"])
        if not n:
            continue
        om, nm = r.get("net_mean_pct"), n.get("net_mean_pct")
        if om is None or nm is None:
            continue
        pairs.append({
            "name": r["name"], "symbol": r.get("symbol", ""),
            "variant": r.get("variant", ""),
            "old": om, "new": nm, "delta": nm - om,
            "old_fills": r.get("fills", 0), "new_fills": n.get("fills", 0),
            "old_pos": om > 0, "new_pos": nm > 0,
        })
    print(f"可比配置 {len(pairs)} 个")
    print()

    deltas = [p["delta"] for p in pairs]
    n_neg = sum(1 for d in deltas if d < 0)
    print(f"净期望变化：均值 {sum(deltas)/len(deltas):+.4f} 个百分点，"
          f"中位 {sorted(deltas)[len(deltas)//2]:+.4f}，"
          f"变负 {n_neg}/{len(deltas)} ({n_neg/len(deltas)*100:.1f}%)")
    print(f"正期望配置：旧 {sum(1 for p in pairs if p['old_pos'])} → "
          f"新 {sum(1 for p in pairs if p['new_pos'])}")
    print()

    print("变化最大的 10 个（新 - 旧）：")
    for p in sorted(pairs, key=lambda x: x["delta"])[:10]:
        print(f"  {p['name']:<44}{p['old']:>+8.3f} → {p['new']:>+8.3f}  "
              f"({p['delta']:>+8.3f})")
    print()

    print("改善最大的 10 个：")
    for p in sorted(pairs, key=lambda x: -x["delta"])[:10]:
        print(f"  {p['name']:<44}{p['old']:>+8.3f} → {p['new']:>+8.3f}  "
              f"({p['delta']:>+8.3f})")
    print()

    # 按变体分解：看是哪一类策略受影响最大
    from collections import defaultdict
    byvar: dict[str, list[float]] = defaultdict(list)
    for p in pairs:
        byvar[p["variant"]].append(p["delta"])
    print("按变体分解：")
    for v, ds in sorted(byvar.items()):
        print(f"  {v:<16}n={len(ds):>3}  均值变化 {sum(ds)/len(ds):+.4f}  "
              f"变负 {sum(1 for d in ds if d < 0)}/{len(ds)}")
    print()

    # DSR：n_trials 必须来自 trial ledger，不许手填
    ledger = TrialLedger(ROOT / "reports" / "trial_ledger.jsonl")
    statuses = ledger.final_status()
    n_trials = len(statuses)
    print(f"trial ledger 试验次数：{n_trials}（真实登记，不是手填）")

    # **digest 里没有 sharpe 字段**，必须从逐笔净收益自己算。
    # 之前直接取 best.get("sharpe") 得到 0.0，DSR 就变成 0.0018 的
    # 无意义数字——报告里会出现「最佳配置 Sharpe=0」，明显是 bug。
    # 这里按「每笔净收益的均值/标准差 × sqrt(每年笔数)」年化。
    # 每年笔数用 总笔数 / 样本年数 估计，样本年数从 bars 推（日线 365）。
    def annual_sharpe(cfg: dict) -> tuple[float, int, float]:
        """从逐笔净收益算年化 Sharpe。

        **优先用结果文件里内嵌的 `nets`**，不再去读 `_out/<name>.json`：
        那些逐配置文件被 `.gitignore` 排除，别人 clone 仓库后算不出 DSR。
        内嵌之后 `scan_results_strict.json` 自包含（1.2MB / 38312 笔）。
        只有内嵌缺失时才回退到读单文件。
        """
        nets = cfg.get("nets")
        bars = cfg.get("bars")
        if nets is None:
            p = HERE / "_out" / f"{cfg['name']}.json"
            if not p.is_file():
                return 0.0, 0, 0.0
            eng = json.loads(p.read_text(encoding="utf-8"))
            nets = eng["runs"]["worst_case"]["stats"].get("nets") or []
            bars = eng["window"]["bars"]
        n = len(nets)
        if n < 3 or not bars:
            return 0.0, n, 0.0
        mean = sum(nets) / n
        var = sum((x - mean) ** 2 for x in nets) / (n - 1)
        sd = var ** 0.5
        if sd <= 0:
            return 0.0, n, mean
        years = max(bars / 365.0, 0.5)
        per_year = n / years
        return mean / sd * (per_year ** 0.5), n, mean

    valid_new = [n for n in new_by.values() if n.get("net_mean_pct") is not None]
    if valid_new:
        print()
        print("DSR（搜索调整后的 Sharpe）——前 5 名：")
        print(f"  {'配置':<40}{'均值%':>9}{'笔数':>6}{'年化SR':>9}{'DSR':>9}")
        ranked = sorted(valid_new, key=lambda x: -x["net_mean_pct"])[:5]
        best_dsr = None
        for cfg in ranked:
            sr, n_f, _ = annual_sharpe(cfg)
            r = EV.deflated_sharpe_ratio(sr, n_trials, n_returns=max(2, n_f))
            print(f"  {cfg['name']:<40}{cfg['net_mean_pct']:>+9.3f}"
                  f"{n_f:>6}{sr:>9.3f}{r['dsr']:>9.4f}")
            if best_dsr is None:
                best_dsr = (cfg["name"], sr, r)
        if best_dsr:
            name, sr, r = best_dsr
            print()
            print(f"  最佳 {name}：Sharpe {sr:.3f}，"
                  f"E[max SR|null]={r['expected_max_sharpe_under_null']:.3f}，"
                  f"DSR={r['dsr']:.4f}  significant={r['significant']}")
            print(f"  {r['note']}")
    print()

    dest = HERE / "_out" / "strict_compare.json"
    dest.write_text(json.dumps({
        "n_old": len(old), "n_new": len(new_by), "n_pairs": len(pairs),
        "delta_mean": round(sum(deltas) / len(deltas), 6),
        "delta_median": round(sorted(deltas)[len(deltas) // 2], 6),
        "n_delta_negative": n_neg,
        "positive_old": sum(1 for p in pairs if p["old_pos"]),
        "positive_new": sum(1 for p in pairs if p["new_pos"]),
        "pairs": pairs,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
