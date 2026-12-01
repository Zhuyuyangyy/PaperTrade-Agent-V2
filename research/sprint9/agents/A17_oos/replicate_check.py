"""A17 · 用 A16 全样本面板复现四个数字，验证 `eval_multi` 的代码路径。

## 这一步不能省

`eval_multi.py` 要在样本外给出结论，前提是**同一段代码在全样本上能重现
A16 的数字**。如果复现不出来，那么样本外的数字只是"另一个程序的输出"，
不是"同一个策略在新数据上的表现"。

期望值（A16, `_out/A16_families.json`, $1M 档）：

| 策略 | 毛 bp | 成本 bp | 净 bp |
|---|---|---|---|
| rev1 | +2.68 | 7.03 | −4.35 |
| rev5 | +0.93 | 3.24 | −2.31 |
| mom20 | +1.24 | 1.80 | −0.56 |
| liq_tilt | +11.48 | 0.43 | +11.04 |

## 已知道的两个差异，先声明

1. **A16 的 adv 用 log 均额**（`nanmean(log(qv))`），本脚本沿用同一写法，
   所以分层结果一致；`live_paper.py` 用算术均额，在实盘上更直观。
   这是刻意的不同，不是 bug——但两边策略不能直接横比绝对值。
2. **动量族的 mirror 自检**：rev1 与 mom1 权重应为精确反号，
   毛收益相加必须为 0。这里顺手再验一次，因为 `sign` 的用法改过。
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

EXPECT = {
    "rev1": {"gross_bp": 2.68, "cost_bp": 7.029, "net_bp": -4.349},
    "rev5": {"gross_bp": 0.933, "cost_bp": 3.24, "net_bp": -2.307},
    "mom20": {"gross_bp": 1.239, "cost_bp": 1.80, "net_bp": -0.561},
    "liq_tilt": {"gross_bp": 11.475, "cost_bp": 0.433, "net_bp": 11.041},
}


def main() -> None:
    z = np.load(PANEL, allow_pickle=True)
    dates = z["dates"].astype(str)
    close = z["close"].astype(np.float64)
    qv = z["qv"].astype(np.float64)
    n_d, n_s = close.shape
    print(f"面板 {n_d} 天 × {n_s} 标的  {dates[0]} .. {dates[-1]}", flush=True)

    # 日期字符串 'YYYY-MM-DD' → 伪 ms 时间戳，只为复用 eval_multi 的 days 接口
    days = np.array([int(d.replace("-", "")) * 1 for d in dates], dtype=np.int64)

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)

    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(20, n_d):
        adv[t] = np.nanmean(logq[t - 20:t], axis=0)

    rows = []
    ok = True
    for name, cfg in E.STRATEGIES.items():
        # 全样本：把评估起点设到最前，等价于不设样本外
        E.EVAL_START_MS = -1
        r = E.run(name, cfg, close, qv, adv, ret, days, dates)
        if r.get("status") != "OK":
            rows.append({"name": name, "status": r.get("status")})
            ok = False
            continue
        exp = EXPECT[name]
        dg = r["gross_bp"] - exp["gross_bp"]
        dc = r["cost_bp"] - exp["cost_bp"]
        dn = r["net_bp"] - exp["net_bp"]
        # A16 是 float32 面板 + 原实现，允许 0.05bp 的浮点/实现差异
        hit = abs(dg) < 0.05 and abs(dc) < 0.05 and abs(dn) < 0.05
        ok &= hit
        rows.append({
            "name": name, "status": "OK", "n_days": r["n_eval_days"],
            "gross_bp": r["gross_bp"], "cost_bp": r["cost_bp"],
            "net_bp": r["net_bp"], "t_nw": r["net_t_nw"],
            "exp_gross": exp["gross_bp"], "exp_cost": exp["cost_bp"],
            "exp_net": exp["net_bp"],
            "d_gross": round(dg, 4), "d_cost": round(dc, 4),
            "d_net": round(dn, 4), "reproduced": bool(hit),
        })
        print(f"  {name:<9} 净 {r['net_bp']:>+7.3f} (exp {exp['net_bp']:>+7.3f}) "
              f"Δ{dn:>+7.4f}  毛 {r['gross_bp']:>+7.3f} 成本 {r['cost_bp']:>6.3f}  "
              f"{'OK' if hit else 'MISMATCH'}", flush=True)

    # 镜像自检：rev1 与 mom1 必须精确反号
    E.EVAL_START_MS = -1
    r_rev = E.run("rev1", E.STRATEGIES["rev1"], close, qv, adv, ret, days, dates)
    r_mom = E.run("mom1",
                  {"lookback": 1, "sign": +1, "ref": 0.0, "desc": "mom1 镜像对照"},
                  close, qv, adv, ret, days, dates)
    m = min(len(r_rev["daily"]), len(r_mom["daily"]))
    a = np.array([d["gross_bp"] for d in r_rev["daily"][:m]])
    b = np.array([d["gross_bp"] for d in r_mom["daily"][:m]])
    mirror = float(np.abs(a + b).max()) if m else float("nan")
    print(f"\n[镜像] rev1 + mom1 毛收益最大偏差 {mirror:.3e}bp over {m}d "
          f"-> {'PASS' if mirror < 1e-6 else 'FAIL'}", flush=True)

    res = {
        "purpose": "验证 eval_multi.py 的代码路径能在 A16 全样本上复现原结论",
        "panel": {"days": int(n_d), "symbols": int(n_s),
                  "first": dates[0], "last": dates[-1]},
        "replicated_all": bool(ok),
        "tolerance_bp": 0.05,
        "mirror_max_abs_bp": mirror,
        "mirror_passed": bool(mirror < 1e-6),
        "rows": rows,
    }
    OUT.mkdir(exist_ok=True)
    p = OUT / "A17_replication_check.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n" + ("全部复现 OK" if ok else "!! 有策略未能复现，样本外结论不可信"))
    print("written", p)


if __name__ == "__main__":
    main()