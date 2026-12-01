"""A17 · 用已有 6.8 年面板做月度滚动评估，给 11 月的样本外结果定位。

## 为什么这一步比样本外更重要

2026-11 只有 29 个交易日，四个策略的 95% CI 全部跨零。也就是说：
**这个样本回答不了「策略好不好」，只能回答「策略在 11 月表现如何」。**

要判断「11 月的 +34.51bp 是不是异常」，需要的是**分布**，不是单点。
手上正好有 2496 天（2020-01 → 2026-10），可以切成 82 个自然月，
每个月独立算一遍四个策略的净收益，得到 82 个观测。

然后把 11 月的数字放进这 82 个月的分布里，看它落在第几百分位。
- 落在 50–90 百分位 → 11 月是普通的好月份，没什么特别
- 落在 >95 百分位 → 11 月确实特殊，值得单独归因
- 落在 <5 百分位 → 11 月的"赚钱"其实在历史里属于常态波动

## 这份数据不是纯幸存者偏差

1080 个标的里 139 个在中途停止交易（941 个活到 2026-10），
各年结束的都有。所以月度分布里包含退市标的的最后一段，
不存在「只统计活下来的」这层偏差。

## 口径

完全复用 `eval_multi` 的 `build_weights` 与 `run`，只把评估起点挪到最前、
再按自然月分组。成本、分层、闸门、排序规则一律不改——
改了就不是同一个策略，分布也就不可比。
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

PANEL = SPRINT / "_tmp" / "panel.npz"
OUT = SPRINT / "_out"
COST = 5e-4

# 样本外那次的结果，用来定位（508 池 / 29 天 / 2026-11）
OOS = {"rev1": -24.495, "rev5": 33.255, "mom20": 34.513, "liq_tilt": 23.615}


def build_panel():
    z = np.load(PANEL, allow_pickle=True)
    dates = z["dates"].astype(str)
    close = z["close"].astype(np.float64)
    qv = z["qv"].astype(np.float64)
    n_d = close.shape[0]
    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(20, n_d):
        adv[t] = np.nanmean(logq[t - 20:t], axis=0)
    return dates, close, qv, ret, adv


def main() -> None:
    dates, close, qv, ret, adv = build_panel()
    n_d = close.shape[0]
    print(f"面板 {n_d} 天  {dates[0]} .. {dates[-1]}", flush=True)

    # 用伪时间戳驱动 eval_multi 的 run()，评估起点设为 -1（全期）
    E.EVAL_START_MS = -1
    fake_days = np.arange(n_d, dtype=np.int64)

    out = {"panel": {"days": int(n_d), "first": dates[0], "last": dates[-1]},
           "cost_one_way": COST,
           "note": "月度滚动，口径与 eval_multi 完全一致；OOS 指 2026-11 的 508 池结果"}

    for name, cfg in E.STRATEGIES.items():
        r = E.run(name, cfg, close, qv, adv, ret, fake_days, dates)
        if r.get("status") != "OK":
            print(f"{name}: {r.get('status')}")
            continue
        daily = r["daily"]

        # 按年月分组
        bym: dict[str, list] = {}
        for d in daily:
            bym.setdefault(d["date"][:7], []).append(d["net_bp"])
        months = sorted(bym)
        mret = np.array([np.mean(bym[m]) for m in months])
        ndays = np.array([len(bym[m]) for m in months])

        # 只保留天数够的月份（避免半天月份污染分布）
        good = ndays >= 15
        mv = mret[good]
        mlist = [m for m, g in zip(months, good) if g]

        oos = OOS[name]
        pct = float((mv < oos).mean() * 100)      # 11 月落在第几百分位
        out[name] = {
            "n_months": int(mv.size),
            "monthly_mean_bp": [round(float(x), 2) for x in mv],
            "months": mlist,
            "all_mean_bp": round(float(mv.mean()), 2),
            "median_bp": round(float(np.median(mv)), 2),
            "std_bp": round(float(mv.std(ddof=1)), 2),
            "pos_months": int((mv > 0).sum()),
            "pct_pos": round(float((mv > 0).mean() * 100), 1),
            "best_month": {"month": mlist[int(np.argmax(mv))],
                           "bp": round(float(mv.max()), 2)},
            "worst_month": {"month": mlist[int(np.argmin(mv))],
                            "bp": round(float(mv.min()), 2)},
            "oos_bp": oos,
            "oos_percentile": round(pct, 1),
            "oos_vs_mean_std": round(float((oos - mv.mean()) / max(mv.std(ddof=1), 1e-9)), 2),
        }
        print(f"\n### {name}   {mv.size} 个月")
        print(f"  月度净 bp: 均值 {mv.mean():+.1f}  中位 {np.median(mv):+.1f}  "
              f"标准差 {mv.std(ddof=1):.1f}")
        print(f"  正收益 {int((mv>0).sum())}/{mv.size} 个月 "
              f"({(mv>0).mean()*100:.0f}%)")
        print(f"  最好 {mlist[int(np.argmax(mv))]} {mv.max():+.1f}bp   "
              f"最差 {mlist[int(np.argmin(mv))]} {mv.min():+.1f}bp")
        print(f"  → 11 月样本外 {oos:+.2f}bp 落在第 {pct:.0f} 百分位 "
              f"({(oos-mv.mean())/max(mv.std(ddof=1),1e-9):+.2f} σ)")

        # 年度符号稳定性：月度波动太大，看年度均值符号更清楚。
        # 只统计 >=8 个月的年份（2020 只有 3 个月，剔除）。
        yrs = [y for y in sorted({m[:4] for m in mlist})
               if sum(1 for m in mlist if m[:4] == y) >= 8]
        signs, annual = [], {}
        for y in yrs:
            v = np.array([x for m, x in zip(mlist, mv) if m[:4] == y])
            signs.append(int(np.sign(v.mean())))
            annual[y] = {"mean_bp": round(float(v.mean()), 2),
                         "pos_months": int((v > 0).sum()), "n": int(v.size)}
        flips = sum(1 for i in range(1, len(signs)) if signs[i] != signs[i - 1])
        out[name]["yearly_sign_stability"] = {
            "full_years": len(yrs),
            "sign_flips": flips,
            "pattern": " ".join(f"{y}{'+' if s > 0 else '-'}" for y, s in zip(yrs, signs)),
            "annual": annual,
        }
        print(f"  年度符号: "
              + " ".join(f"{y}{'+' if s > 0 else '-'}" for y, s in zip(yrs, signs))
              + f"   ({len(yrs)} 个完整年，翻转 {flips} 次)")

    # 横向：四个策略月度相关性（是不是同一个赌注）
    print("\n### 月度收益相关性")
    keys = [k for k in E.STRATEGIES if k in out and "monthly_mean_bp" in out[k]]
    common = None
    for k in keys:
        s = set(out[k]["months"])
        common = s if common is None else (common & s)
    cl = sorted(common or [])
    if len(cl) > 10:
        mat = {}
        for k in keys:
            idx = {m: i for i, m in enumerate(out[k]["months"])}
            mat[k] = np.array([out[k]["monthly_mean_bp"][idx[m]] for m in cl])
        print(f"  {'':<10}" + "".join(f"{k:>10}" for k in keys))
        corr = {}
        for a in keys:
            row = f"  {a:<10}"
            for b in keys:
                c = float(np.corrcoef(mat[a], mat[b])[0, 1])
                corr[f"{a}|{b}"] = round(c, 3)
                row += f"{c:>10.2f}"
            print(row)
        out["monthly_corr"] = corr

    out["verdict_note"] = (
        "11 月落在分布的哪一端，决定它是「普通好月份」还是「异常样本」。"
        "若落在 50-90 百分位，说明 mom20 的 +34bp 属于历史常态波动，"
        "不必单独归因，但也不能据此认为策略有效——因为 82 个月里"
        "正收益月份占比才是真正的判据。")

    (OUT / "A17_monthly_walkforward.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\nwritten", OUT / "A17_monthly_walkforward.json")


if __name__ == "__main__":
    main()