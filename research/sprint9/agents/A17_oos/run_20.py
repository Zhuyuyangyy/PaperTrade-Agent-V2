"""A17 · 跑全部 21 条公开策略的横向对比矩阵。

## 输出四张表

表1 主表：策略 × (full/dev/test) 的年化、NW t、DSR
表2 成本敏感性：5bp / 12bp / 25bp
表3 四象限归因
表4 安慰剂：随机选股对照

## 关于多重比较

21 条策略 = 21 次试验。DSR 的 n_trials 必须设 21，不是 1。
若某策略 DSR < 0.95，它的"显著"就是 21 次里挑出来的运气。
这条纪律比任何单个数字都重要。
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"
TMP = SPRINT / "_tmp"

from replication_bench import (  # noqa: E402
    Panel, backtest, deflated_sharpe, load_panel, metrics, nw_t, split_windows,
)
import strategies_20 as S  # noqa: E402

N_TRIALS = 21
COSTS = [5e-4, 12e-4, 25e-4]


def eval_one(p: Panel, fn, cost: float, wins: dict) -> dict:
    bt = backtest(p, fn, cost)
    out = {}
    if bt.mask.sum() < 100:
        return {"status": "NO_DATA", "n": int(bt.mask.sum())}
    for tag, m in wins.items():
        out[tag] = metrics(bt.net, bt.mask & m, tag)
    out["status"] = "OK"
    out["avg_turn"] = round(float(np.nanmean(bt.turn[bt.mask])), 4)
    out["avg_legs"] = round(float(np.nanmean(bt.n_legs[bt.mask])), 1)
    full = out.get("full", {})
    if full.get("sharpe") is not None and full.get("n"):
        out["dsr"] = round(deflated_sharpe(full["sharpe"] / math.sqrt(365),
                                           full["n"], N_TRIALS), 4)
    return out


def placebo(p: Panel, fn, cost: float, n_iter: int = 200, seed: int = 7) -> dict:
    """安慰剂：保持每期腿数与层结构，把信号替换成随机数。

    这是检验"信号是否真的带来信息"最直接的方法。
    若真实 alpha 落在随机分布的中间，这条策略的选股毫无信息含量。
    """
    rng = np.random.default_rng(seed)
    base = backtest(p, fn, cost)
    real = base.net[base.mask]
    real_ann = float(np.prod(1 + real) ** (365.0 / max(real.size, 1)) - 1)

    alphas = []
    for it in range(n_iter):
        def rnd_fn(pp, t, _r=rng):
            w = fn(pp, t)
            if w is None:
                return None
            nz = np.where(w != 0)[0]
            if nz.size < 10:
                return w
            # 打乱符号分配：保持多头腿数/空头腿数不变，随机指定哪些标的做多
            pos = w[nz] > 0
            n_long = int(pos.sum())
            perm = _r.random(nz.size) < (n_long / nz.size)
            w2 = np.zeros_like(w)
            # 保持权重绝对值，只随机重排正负号
            mags = np.abs(w[nz])
            signs = np.where(perm, 1.0, -1.0)
            w2[nz] = mags * signs
            return w2

        b = backtest(p, rnd_fn, cost)
        r = b.net[b.mask]
        if r.size < 100:
            continue
        alphas.append(float(np.prod(1 + r) ** (365.0 / r.size) - 1))

    alphas = np.array(alphas)
    if alphas.size < 20:
        return {"status": "FAILED"}
    pct = float((alphas < real_ann).mean())
    return {"real_ann": round(real_ann, 6),
            "placebo_median": round(float(np.median(alphas)), 6),
            "placebo_p95": round(float(np.quantile(alphas, 0.95)), 6),
            "percentile": round(pct, 4),
            "n_iter": int(alphas.size)}


def main():
    t0 = time.time()
    p = load_panel()
    wins = split_windows(p)
    fund_path = TMP / "funding_daily.npy"
    fund_day = np.load(fund_path) if fund_path.exists() else None
    if fund_day is None:
        print("!! 缺资金费矩阵，族 C 跳过")

    reg = S.registry(fund_day)
    print(f"面板 {p.n_d} 天 × {p.n_s} 标的  {p.dates[0]} .. {p.dates[-1]}")
    print(f"策略数 {len(reg)}  试验惩罚 N={N_TRIALS}")
    print("=" * 122)

    rows = []
    for item in reg:
        t1 = time.time()
        r12 = eval_one(p, item["fn"], 12e-4, wins)
        r = {"id": item["id"], "name": item["name"], "family": item["family"],
             "src": item["src"], "note": item["note"], "main": r12}
        if r12.get("status") == "OK":
            r["cost"] = {}
            for c in COSTS:
                if c == 12e-4:
                    r["cost"][str(int(c * 1e4))] = r12["full"]
                else:
                    rr = eval_one(p, item["fn"], c, {"full": wins["full"]})
                    r["cost"][str(int(c * 1e4))] = rr.get("full", {})
        rows.append(r)
        f = r12.get("full", {})
        if f:
            print(f"{item['id']:3s} {item['name']:<16s} "
                  f"full {f['ann']:>+8.2%} t={f['nw_t']:>+6.2f} "
                  f"DSR={r12.get('dsr', float('nan')):.3f} | "
                  f"dev {r12['dev']['ann']:>+8.2%} | test {r12['test']['ann']:>+8.2%} | "
                  f"turn {r12['avg_turn']:.2f}  ({time.time() - t1:.0f}s)", flush=True)
        else:
            print(f"{item['id']:3s} {item['name']:<16s} NO_DATA", flush=True)

    # ---- 安慰剂（只对 DSR 较高的做，省时间）----
    print("\n" + "=" * 122)
    print("安慰剂检验：随机打乱多空标签，看真实 alpha 的分位")
    print("=" * 122)
    cands = [r for r in rows if r["main"].get("status") == "OK"]
    cands.sort(key=lambda r: -(r["main"].get("dsr") or 0))
    for r in cands[:6]:
        item = next(x for x in reg if x["id"] == r["id"])
        pl = placebo(p, item["fn"], 12e-4, n_iter=200)
        r["placebo"] = pl
        if pl.get("status") != "FAILED":
            print(f"{r['id']:3s} {r['name']:<16s} real {pl['real_ann']:>+8.2%}  "
                  f"随机中位 {pl['placebo_median']:>+8.2%}  "
                  f"p95 {pl['placebo_p95']:>+8.2%}  分位 {pl['percentile']:.1%}")
        else:
            print(f"{r['id']:3s} {r['name']:<16s} 安慰剂失败")

    # ---- 四象限归因 ----
    print("\n" + "=" * 122)
    print("四象限归因")
    print("=" * 122)
    quad = {"A 我们实现有问题": [], "B 缺乏交易优势": [], "C 因子已失效": [],
            "D 值得继续": [], "E 数据不足": []}
    for r in rows:
        m = r["main"]
        if m.get("status") != "OK":
            quad["E 数据不足"].append(f"{r['id']} {r['name']}")
            continue
        f, dv, ts = m["full"], m["dev"], m["test"]
        dsr = m.get("dsr") or 0
        if dsr >= 0.95 and ts["ann"] > 0:
            quad["D 值得继续"].append(
                f"{r['id']} {r['name']} (DSR {dsr:.2f}, test {ts['ann']:+.1%})")
        elif dv["ann"] > 0.05 and ts["ann"] < 0:
            quad["C 因子已失效"].append(
                f"{r['id']} {r['name']} (dev {dv['ann']:+.1%} → test {ts['ann']:+.1%})")
        elif f["ann"] <= 0:
            quad["B 缺乏交易优势"].append(
                f"{r['id']} {r['name']} (full {f['ann']:+.1%})")
        else:
            quad["B 缺乏交易优势"].append(
                f"{r['id']} {r['name']} (full {f['ann']:+.1%}, DSR {dsr:.2f} 不足)")
    for k, v in quad.items():
        print(f"\n[{k}]  {len(v)} 条")
        for x in v:
            print(f"    {x}")

    out = {"panel": {"days": p.n_d, "symbols": p.n_s,
                     "first": p.dates[0], "last": p.dates[-1]},
           "n_trials": N_TRIALS, "costs_bp": [int(c * 1e4) for c in COSTS],
           "rows": rows, "quadrant": quad,
           "seconds": round(time.time() - t0, 1)}
    with open(OUT / "A17_replication_20.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n耗时 {time.time() - t0:.0f}s → {OUT / 'A17_replication_20.json'}")


if __name__ == "__main__":
    main()