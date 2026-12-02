"""环境分类器假说的三元一致性检验 + 年度稳健性。

## 假说

`discipline_placebo.py` 得到一个反常但自洽的结果：

| 策略 | 与大盘方向的关系 | 预测 REG 效应 | 实测 |
|---|---|---|---|
| mom20   | 同向（趋势跟随） | 正向       | +2.21% → +26.59% |
| rev5    | 反向（逆势）     | 反向       | 正向 -14.78%，反向 +12.80% |
| liq_tilt| 无关             | 无（只降仓损失） | ΔMDD ~0，年化等于随机组 |

三个全部命中。如果这是巧合，要先把它排除掉。

**REG 不是"降仓规则"，而是"市场状态分类器"**：
BTC 在 200 日线上方 = 趋势环境 → 动量有效；下方 = 震荡环境 → 反转有效。

## 这个检验要做三件事

1. **符号一致性**：把 momentum/reversal 两个纯信号在同一状态下分别跑，
   直接看「趋势环境下 mom > rev」「震荡环境下 rev > mom」是否成立。
   这是对假说的直接检验，不经过任何策略包装。
2. **年度稳健性**：2024/2025/2026 三年分开看，防单年撑起。
3. **状态切换次数**：诚实报出样本里到底发生了多少次穿越。
   如果只有 3–4 次，那么无论数字多漂亮，"验证"两个字都不能用。

## 判据（先写死）

- 符号一致性：两个状态下都要成立，且三年里至少 2 年成立 → PASS
- 若切换次数 < 8，一律标 `INSUFFICIENT_REGIME_SWITCHES`，不给结论
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from discipline_generality import (PANEL, adv_from_qv, ann, build_wmatrix,  # noqa: E402
                                   mdd, sharpe)
from eval_multi import STRATEGIES  # noqa: E402

OOS_START = "2024-01-01"


def rolling_ma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    for t in range(n - 1, len(x)):
        seg = x[t - n + 1:t + 1]
        if np.isfinite(seg).all():
            out[t] = seg.mean()
    return out


def main() -> None:
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    close = d["close"].astype(float)
    qv = d["qv"].astype(float)
    close = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    n_d = close.shape[0]
    bi = syms.index("BTCUSDT")
    mkt = close[:, bi]
    ma200 = rolling_ma(mkt, 200)

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    retx = np.zeros_like(ret)
    retx[:-1] = np.nan_to_num(ret[1:], nan=0.0)
    adv = adv_from_qv(qv, n_d)

    oos = np.array([x >= OOS_START for x in dates])
    yrs = np.array([x[:4] for x in dates])
    start = int(np.argmax(oos))

    # ---- 状态序列 ----
    above = np.array([np.isfinite(ma200[t]) and mkt[t] > ma200[t]
                      for t in range(n_d)])
    valid_ma = np.isfinite(ma200)
    sw = int(np.sum((above[1:] != above[:-1]) & valid_ma[1:] & valid_ma[:-1]))
    sw_oos = int(np.sum((above[1:] != above[:-1]) & valid_ma[1:] & valid_ma[:-1]
                        & oos[1:]))
    print("=" * 100)
    print(f"环境分类器检验   样本外 {dates[start]} → {dates[-1]}（{int(oos.sum())} 日）")
    print(f"BTC 穿越 200 日线：全样本 {sw} 次，样本外 {sw_oos} 次")
    print(f"样本外处于趋势环境（线上）比例 "
          f"{above[start:].mean() * 100:.1f}%")
    print("=" * 100)

    # ---- 直接检验：同一状态下 mom vs rev ----
    Ws = {}
    for name in ("mom20", "rev5", "liq_tilt"):
        Ws[name] = build_wmatrix(STRATEGIES[name], close, qv, adv, ret)

    def daily_net(W):
        n_d_, n_s = W.shape
        net = np.zeros(n_d_)
        prev = np.zeros(n_s)
        for t in range(n_d_):
            w = W[t].astype(float)
            g = float(np.nansum(w * retx[t]))
            turn = float(np.abs(w - prev).sum()) / 2.0
            net[t] = g - turn * 5e-4
            prev = w
        return net

    nets = {k: daily_net(v) for k, v in Ws.items()}

    print("\n[检验 1] 状态下分组的裸信号表现（不加任何缩放，只做分组统计）")
    print("-" * 100)
    print(f"{'策略':<10}{'趋势环境':>14}{'震荡环境':>14}{'差(趋势-震荡)':>16}  判定")
    res1 = {}
    for name, net in nets.items():
        up = net[start:][above[start:]]
        dn = net[start:][~above[start:]]
        diff = ann(up) - ann(dn)
        res1[name] = {"up_ann": ann(up), "dn_ann": ann(dn), "diff": diff,
                      "n_up": int(up.size), "n_dn": int(dn.size)}
        print(f"{name:<10}{ann(up) * 100:>+13.2f}%{ann(dn) * 100:>+13.2f}%"
              f"{diff * 100:>+15.2f}pp")

    # ---- 逐年 ----
    print("\n[检验 2] 逐年拆解（防单年撑起）")
    print("-" * 100)
    res2 = {}
    hdr = f"{'年份':<8}{'线上天数':>10}{'线下天数':>10}"
    for name in nets:
        hdr += f"{name + '线上':>13}{name + '线下':>13}"
    print(hdr)
    for y in sorted(set(yrs[start:])):
        m = (yrs == y) & oos
        line = f"{y:<8}{int((m & above).sum()):>10}{int((m & ~above).sum()):>10}"
        rec = {"n_up": int((m & above).sum()), "n_dn": int((m & ~above).sum())}
        for name, net in nets.items():
            u = ann(net[m & above])
            v = ann(net[m & ~above])
            line += f"{u * 100:>+12.1f}%{v * 100:>+12.1f}%"
            rec[name] = {"up": u, "dn": v}
        print(line)
        res2[y] = rec

    # ---- 符号一致性判定 ----
    print("\n[检验 3] 假说判定：趋势环境下动量应优于反转，震荡环境下反转应优于动量")
    print("-" * 100)
    ok_up = res1["mom20"]["up_ann"] > res1["rev5"]["up_ann"]
    ok_dn = res1["rev5"]["dn_ann"] > res1["mom20"]["dn_ann"]
    yrs_ok = []
    for y, rec in res2.items():
        u = rec["mom20"]["up"] > rec["rev5"]["up"]
        d_ = rec["rev5"]["dn"] > rec["mom20"]["dn"]
        yrs_ok.append((y, bool(u), bool(d_)))
    print(f"  趋势环境 mom20({res1['mom20']['up_ann'] * 100:+.1f}%) > "
          f"rev5({res1['rev5']['up_ann'] * 100:+.1f}%) ?  {'是' if ok_up else '否'}")
    print(f"  震荡环境 rev5({res1['rev5']['dn_ann'] * 100:+.1f}%) > "
          f"mom20({res1['mom20']['dn_ann'] * 100:+.1f}%) ?  {'是' if ok_dn else '否'}")
    print("  逐年：")
    for y, u, d_ in yrs_ok:
        print(f"    {y}  线上 mom>rev {'✓' if u else '✗'}   "
              f"线下 rev>mom {'✓' if d_ else '✗'}")
    n_year_ok = sum(1 for _, u, d_ in yrs_ok if u and d_)

    verdict = ("PASS" if (ok_up and ok_dn and n_year_ok >= 2) else "FAIL")
    if sw_oos < 8:
        verdict = "INSUFFICIENT_REGIME_SWITCHES"
    print(f"\n  → {verdict}（样本外切换 {sw_oos} 次"
          f"{'，低于 8 次门槛' if sw_oos < 8 else ''}）")

    out = {
        "regime": {"switches_all": sw, "switches_oos": sw_oos,
                   "above_frac_oos": float(above[start:].mean())},
        "grouped": res1, "yearly": res2,
        "checks": {"mom_gt_rev_above": bool(ok_up),
                   "rev_gt_mom_below": bool(ok_dn),
                   "years_both_ok": n_year_ok},
        "verdict": verdict,
    }
    p = HERE.parents[1] / "_out" / "A17_regime_classifier.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=float),
                 encoding="utf-8")
    print("written", p)


if __name__ == "__main__":
    main()