"""A17 · 分窗口 breakeven：成本韧性救不了失效的因子。

## 上一张表藏着的陷阱

`cost_sensitivity.py` 显示 D3/A1/A5/A3/A2 的 breakeven 在 51~126bp，
看起来"成本完全不是问题"。但其中 A1、A3 的检验段（2024-2026）是负的
（−7.96%、−8.66%）。

**一条策略在 2020-2023 能扛 88bp 成本，不代表它在 2024-2026 能扛任何成本。**
如果检验段的 breakeven 掉到 3bp 以下，那它连 maker 都做不了。

## 判据

| 情形 | 含义 |
|---|---|
| 检验段 breakeven > 12bp | 成本不是障碍，因子可能仍有效 |
| 检验段 breakeven 在 3~12bp | 只能靠 maker，容错极窄 |
| 检验段 breakeven < 3bp | 现实中不可交易，无论成本多低 |
| 检验段 breakeven = 0（零成本亦亏） | 因子已死 |

## 一句必须写在代码里的话

成本韧性与因子有效性是**两个独立维度**。一张"成本敏感性矩阵"如果只
看全样本，会系统性地把"曾经有效但已失效"的策略排到最前面——
因为它们往往换手低（老因子的信号变化慢）。这是本轮最容易犯的错。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"

from replication_bench import load_panel, WARM, DEV_END, TEST_START  # noqa: E402
import strategies_20 as S  # noqa: E402
from cost_sensitivity import ann_at, breakeven, raw_path  # noqa: E402

ANCHORS = [0.0, 3e-4, 5e-4, 12e-4, 25e-4]


def main():
    p = load_panel()
    fund = np.load(SPRINT / "_tmp" / "funding_daily.npy")
    reg = S.registry(fund)
    ds = np.array(p.dates)
    w_dev = ds < DEV_END
    w_test = ds >= TEST_START
    w_full = np.ones(len(ds), dtype=bool)

    print("=" * 120)
    print("分窗口 breakeven：成本韧性 vs 因子有效性")
    print("=" * 120)

    rows = []
    for item in reg:
        g, tn, m = raw_path(p, item["fn"])
        if g.size < 100:
            continue
        # 注意：raw_path 返回的 g/tn 已按 mask 压缩，掩码需重建
        idx = np.where(m)[0]
        rec = {"id": item["id"], "name": item["name"]}
        for tag, win in (("full", w_full), ("dev", w_dev), ("test", w_test)):
            sel = win[idx]
            gg, tt = g[sel], tn[sel]
            if gg.size < 100:
                rec[tag] = {"n": int(gg.size), "be_bp": None, "status": "no_data"}
                continue
            be, st = breakeven(gg, tt)
            rec[tag] = {
                "n": int(gg.size),
                "gross_ann": round(ann_at(gg, tt, 0.0), 6),
                "turn": round(float(tt.mean()), 4),
                "be_bp": round(be * 1e4, 3) if np.isfinite(be) else None,
                "status": st,
                "ann_by_cost": {str(round(c * 1e4)): round(ann_at(gg, tt, c), 6)
                                for c in ANCHORS},
            }
        rows.append(rec)

    # 按检验段 breakeven 排序（这才是决策依据）
    def key(r):
        v = r["test"].get("be_bp")
        return -(v if v is not None else -1)

    rows.sort(key=key)

    print(f"\n{'策略':<20s} {'全样本':>9s} {'开发段':>9s} {'检验段':>9s}  "
          f"{'全BE':>8s} {'开BE':>8s} {'检BE':>8s}  判定")
    print("-" * 120)
    verdict = {}
    for r in rows:
        if r["test"].get("be_bp") is None:
            continue
        fbe = r["full"]["be_bp"]
        dbe = r["dev"].get("be_bp")
        tbe = r["test"]["be_bp"]
        if tbe is None:
            v = "无数据"
        elif tbe <= 0:
            v = "✗ 检验段零成本亦亏"
        elif tbe < 3:
            v = "✗ 现实中不可交易"
        elif tbe < 12:
            v = "△ 只能 maker，容错窄"
        else:
            v = "○ 成本非障碍"
        verdict[r["id"]] = v
        f_s = f"{fbe:.1f}" if fbe is not None else "—"
        d_s = f"{dbe:.1f}" if dbe is not None else "—"
        print(f"{r['id'] + ' ' + r['name']:<20s} "
              f"{r['full']['gross_ann']:>+8.2%} "
              f"{r['dev'].get('gross_ann', float('nan')):>+8.2%} "
              f"{r['test'].get('gross_ann', float('nan')):>+8.2%}  "
              f"{f_s:>8s} {d_s:>8s} {tbe:>7.1f}  {v}")

    print("\n" + "=" * 120)
    print("关键：全样本 breakeven 排名 vs 检验段 breakeven 排名")
    print("=" * 120)
    by_full = sorted([r for r in rows if r["full"]["be_bp"] is not None],
                     key=lambda r: -r["full"]["be_bp"])
    by_test = sorted([r for r in rows if r["test"].get("be_bp") is not None],
                     key=lambda r: -r["test"]["be_bp"])
    print(f"{'名次':<5s} {'按全样本 BE 排序':<26s} {'按检验段 BE 排序':<26s}")
    print("-" * 120)
    for i in range(min(8, len(by_full), len(by_test))):
        a = by_full[i]
        b = by_test[i]
        print(f"{i + 1:<5d} {a['id'] + ' ' + a['name']:<26s} "
              f"{b['id'] + ' ' + b['name']:<26s}")

    # 检验段唯一值得看的：成本非障碍 且检验段为正
    print("\n" + "=" * 120)
    print("检验段同时满足「成本非障碍」且「净收益为正」的策略")
    print("=" * 120)
    good = [r for r in rows
            if (r["test"].get("be_bp") or 0) >= 12
            and r["test"]["ann_by_cost"].get("12", -9) > 0]
    if not good:
        print("  无。")
    for r in good:
        print(f"  {r['id']} {r['name']}: 检验段毛 {r['test']['gross_ann']:+.2%}, "
              f"BE {r['test']['be_bp']:.1f}bp, 12bp 净 {r['test']['ann_by_cost']['12']:+.2%}, "
              f"换手 {r['test']['turn']:.3f}")

    out = {"rows": rows, "verdict": verdict,
           "anchors_bp": [round(c * 1e4) for c in ANCHORS]}
    with open(OUT / "A17_cost_by_window.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n→ {OUT / 'A17_cost_by_window.json'}")


if __name__ == "__main__":
    main()