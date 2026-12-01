"""A17 · 对 `eval_multi` 的两个缺陷做归因，看每个缺陷各贡献多少。

## 缺陷 1：末日未收盘

`pull_all.py` 拉到 2026-12-01 14:32（UTC 06:32），当日 1h bar 聚合出的
"收盘价"其实是**半天价格**。它被写进面板当作完整交易日，于是：
  - 这一天的收益 = 半天的涨跌，不是全天
  - 它作为 `ret[t]` 进入信号，又被下一日用 `ret[t+1]` 兑现
`live_paper.py` 里我用 `int(r[6]) < now` 挡掉了未收盘 bar，
但 `pull_all.py` → `fetch_live.daily_from_1h` 这条路径**没有挡**。

## 缺陷 2：池子按末日成交额选，属于前视选择偏差

`pull_all.py` 先按 2026-12-01 的 24h 成交额取前 200，再回看 2026-09 起的数据。
于是「现在火」的标的被选进来，而它们恰好是过去 3 个月涨幅最大的
（FIGHT 前 20 日均额 $1.0M → 末 20 日 $81.6M，放大 80 倍；EVAA 79 倍）。
mom20 在「已实现 20 日涨幅」排序上做多最强的，等于**按选拔标准本身下注**。

## 三个口径，各跑一遍

| 口径 | 末日 | 池子 | 用途 |
|---|---|---|---|
| raw | 含未收盘 | 末日额前 200 | 复现刚才的 +107.81bp |
| drop_last | 剔除未收盘 | 末日额前 200 | 隔离缺陷 1 |
| clean | 剔除未收盘 | **预热期均额**前 200 | 隔离缺陷 2，这是唯一可下的结论 |

`clean` 口径下池子按 2026-09 至 2026-10 的**预热期**均额选，
那段时间不参与盈亏评估，且在选择时点上先于评估窗口——
这与 A16 的 PIT（point-in-time）口径一致。
但它仍不是完美 PIT：真正的 PIT 需要 11 月每日重新排名，
而日报表在这里只能退一步。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import eval_multi as E                                    # noqa: E402

CACHE = SPRINT / "_cache" / "oos"
OUT = SPRINT / "_out"
EVAL_START_MS = 1793491200000
# 2026-12-01 未收盘（本机时间 14:32，UTC 06:32），必须剔除
LAST_CLOSED_MS = 1796083200000        # 2026-12-01 00:00 UTC 之后一天=12-02，见下


def build(mode: str):
    raw = json.loads((CACHE / "daily_oos.json").read_text(encoding="utf-8"))

    # ---- 缺陷 1：剔除未收盘的末日 ----
    days_all = sorted({r[0] for s in raw for r in raw[s]})
    if mode in ("drop_last", "clean"):
        # 最后一天 2026-12-01 的 bar 未走完（拉取时刻 UTC 06:32）
        cutoff = days_all[-2]
        for s in list(raw):
            raw[s] = [r for r in raw[s] if r[0] <= cutoff]

    # ---- 缺陷 2：池子选择时点 ----
    if mode == "clean":
        # 只用预热期（<= 2026-10-31）的均额排名，评估期数据不参与选拔
        warm_end = 1793491200000 - 1
        score = {}
        for s, rows in raw.items():
            w = [r[5] for r in rows if r[0] <= warm_end]
            if len(w) >= 20:
                score[s] = float(np.mean(np.log(np.maximum(w, 1.0))))
        keep = set(sorted(score, key=lambda s: score[s], reverse=True)[:200])
        raw = {s: v for s, v in raw.items() if s in keep}

    syms = sorted(raw)
    days = sorted({r[0] for s in syms for r in raw[s]})
    di = {d: i for i, d in enumerate(days)}
    n_d, n_s = len(days), len(syms)
    close = np.full((n_d, n_s), np.nan)
    qv = np.full((n_d, n_s), np.nan)
    for j, s in enumerate(syms):
        for r in raw[s]:
            i = di[r[0]]
            close[i, j] = r[4]
            qv[i, j] = r[5]
    return np.array(days), np.array(syms), close, qv


def main() -> None:
    import datetime as dt
    all_res = {}
    for mode in ("raw", "drop_last", "clean"):
        days, syms, close, qv = build(mode)
        n_d, n_s = close.shape
        ds = [dt.datetime.fromtimestamp(d / 1000, dt.timezone.utc)
              .date().isoformat() for d in days]

        ret = np.full_like(close, np.nan)
        ret[1:] = close[1:] / close[:-1] - 1.0
        ret = np.clip(ret, -0.9, 3.0)
        logq = np.log(np.maximum(qv, 1.0))
        adv = np.full_like(close, np.nan)
        for t in range(20, n_d):
            adv[t] = np.nanmean(logq[t - 20:t], axis=0)

        E.EVAL_START_MS = EVAL_START_MS
        rows = {}
        for name, cfg in E.STRATEGIES.items():
            r = E.run(name, cfg, close, qv, adv, ret, days, ds)
            rows[name] = r
        all_res[mode] = {"n_days": n_d, "n_syms": n_s,
                         "first": ds[0], "last": ds[-1], "rows": rows}
        print(f"\n### {mode}   面板 {n_d}d × {n_s}s   {ds[0]}..{ds[-1]}")
        for name in E.STRATEGIES:
            r = rows[name]
            if r.get("status") != "OK":
                print(f"  {name:<9} {r.get('status')}")
                continue
            print(f"  {name:<9} net {r['net_bp']:>9.2f}bp  t {r['net_t_nw']:>6.2f}  "
                  f"毛 {r['gross_bp']:>9.2f}  成本 {r['cost_bp']:>5.2f}  "
                  f"累计 {r['window_return_pct']:>7.2f}%  n={r['n_eval_days']}")

    # 归因：每个缺陷单独贡献多少
    print("\n" + "=" * 78)
    print("归因：净收益变化（bp/日）")
    print(f"{'策略':<10}{'raw':>10}{'−末日':>10}{'−末日−选择偏差':>18}")
    print("-" * 78)
    for name in E.STRATEGIES:
        a = all_res["raw"]["rows"][name].get("net_bp")
        b = all_res["drop_last"]["rows"][name].get("net_bp")
        c = all_res["clean"]["rows"][name].get("net_bp")
        print(f"{name:<10}{a:>10.2f}{b:>10.2f}{c:>18.2f}"
              f"   (末日 {b-a:+.2f}, 选择偏差 {c-b:+.2f})")
    print("=" * 78)

    out = {
        "purpose": ("隔离 eval_multi 两个缺陷的贡献：末日未收盘 + 池子前视选择偏差"),
        "defects": {
            "unclosed_last_day": ("2026-12-01 的 1h bar 在 UTC 06:32 拉取时未走完，"
                                  "半天价格被当日线用"),
            "selection_bias": ("池子按 2026-12-01 的 24h 额取前 200，"
                               "再回看 09 月起数据 → 选进的都是已大涨的标的"),
        },
        "modes": {
            m: {"panel": {k: v for k, v in d.items() if k != "rows"},
                "results": {n: {k: r[k] for k in
                                ("status", "net_bp", "net_t_nw", "gross_bp",
                                 "cost_bp", "window_return_pct", "n_eval_days",
                                 "net_ci95_bp") if k in r}
                            for n, r in d["rows"].items()}}
            for m, d in all_res.items()
        },
        "verdict_note": ("只有 clean 口径可以下结论。raw 的 mom20 +107.81bp "
                         "是选择偏差的产物，不是 alpha。"),
    }
    (OUT / "A17_defect_attribution.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("written", OUT / "A17_defect_attribution.json")


if __name__ == "__main__":
    main()