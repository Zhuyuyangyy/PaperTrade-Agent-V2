"""状态切换组合 + 纪律层：能不能变成一个真能跑的东西，以及它在 2020–2023 是否还成立。

## 候选结构（从 regime 检验里长出来的）

    BTC > MA200  → mom20（趋势跟随）
    BTC < MA200  → rev5（逆势反转）

这不是我拍脑袋想的：`regime_classifier_test.py` 里 2024/2025/2026 三年、
两个状态下、符号全部一致。但它有一个致命的方法论问题——

**这条规则是我在 2024–2026 上挑出来的。** 它在这个窗口的所有数字都是样本内的。
在这个窗口上再怎么算夏普、算 CI，都是自我循环。

唯一有意义的检验：**推到 2020-01 → 2023-12**。
那 4 年 A16 研究过、但这条「状态切换」规则从没在它上面调过参数。
如果规则在 2020–2023 也成立，它才有资格叫发现；如果只在 2024+ 成立，
那就是 28 次穿越上的过拟合。

## 四组对照

| 代号 | 结构 |
|---|---|
| SWITCH | 纯状态切换，无纪律层 |
| SWITCH_D | 状态切换 + 波动率目标 + 回撤熔断 + 连亏缩仓 |
| MOM_ONLY | 全期只跑 mom20（不论状态） |
| REV_ONLY | 全期只跑 rev5 |
| BTC_BH | BTC 买入持有（基准） |
| TBIL | 4% 无风险（基准） |

## 判据（先写死，不许事后改）

1. 2020–2023（**规则未见过的** 4 年）年化 > BTC 买入持有 → 必要条件
2. 2020–2023 MDD 优于 BTC 买入持有 → 必要条件
3. 两个窗口（20-23 / 24-26）都为正 → 必要条件
4. 加纪律层后 MDD 下降且 Calmar 上升 → 加分项，不是必要条件

## 一个必须诚实标注的点

rev5 在 A16 全样本上是 **−2.31bp/日**（净、扣费后）。
它在这里"有效"完全依赖 regime 分组。所以 SWITCH 组合的真实身份是：
「61% 的时间持有 mom20，39% 的时间持有 rev5」，
而不是「找到一个稳定赚钱的策略」。报告里必须这么写。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from discipline_generality import (PANEL, adv_from_qv, ann, build_wmatrix,  # noqa: E402
                                   mdd, sharpe, vol)
from eval_multi import COST_ONE_WAY, STRATEGIES  # noqa: E402

W_DEV = "2020-01-01"     # 规则未在这段上挑过 → 真检验
W_OOS = "2024-01-01"
TARGET_VOL = 0.25
DD_TRIGGER = 0.15
DD_COOLDOWN = 10
AM_LB, AM_SCALE = 3, 0.5
VOL_CAP, VOL_FLOOR = 1.5, 0.2


def rolling_ma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    for t in range(n - 1, len(x)):
        seg = x[t - n + 1:t + 1]
        if np.isfinite(seg).all():
            out[t] = seg.mean()
    return out


def daily_net(W, retx) -> np.ndarray:
    n_d, n_s = W.shape
    net = np.zeros(n_d)
    prev = np.zeros(n_s)
    for t in range(n_d):
        w = W[t].astype(float)
        g = float(np.nansum(w * retx[t]))
        turn = float(np.abs(w - prev).sum()) / 2.0
        net[t] = g - turn * COST_ONE_WAY
        prev = w
    return net


def disciplined(net_src: np.ndarray, ma_ok: np.ndarray, shift: int = 0) -> np.ndarray:
    """在已算好的日收益序列上叠加账户层。

    注意：在收益序列上缩放与在权重上缩放不完全等价（换手成本不随缩放线性变化），
    但这里先用这个近似，并在报告里显式标注。真正上线时必须在权重层做。
    """
    n_d = len(net_src)
    out = np.zeros(n_d)
    eq = peak = 1.0
    cooled = 0
    for t in range(n_d):
        s = 1.0
        i = t - shift
        if i >= 0:
            h = out[max(0, i - 20):i]
            if h.size >= 10:
                rv = h.std(ddof=1) * np.sqrt(365)
                if rv > 0:
                    s *= float(np.clip(TARGET_VOL / rv, VOL_FLOOR, VOL_CAP))
            if not ma_ok[i]:
                s *= 0.0
            h2 = out[max(0, i - AM_LB):i]
            if h2.size == AM_LB and h2.sum() < 0:
                s *= AM_SCALE
            if cooled > 0:
                cooled -= 1
                s = 0.0
                if cooled == 0:
                    peak = eq
            elif eq / peak - 1.0 < -DD_TRIGGER:
                s = 0.0
                cooled = DD_COOLDOWN
        out[t] = net_src[t] * s
        eq *= (1 + out[t])
        peak = max(peak, eq)
    return out


def stats(tag: str, r: np.ndarray) -> dict:
    return {"tag": tag, "ann": ann(r), "mdd": mdd(r), "sharpe": sharpe(r),
            "vol": vol(r), "calmar": (ann(r) / abs(mdd(r))
                                      if mdd(r) else float("nan")),
            "total": float(np.prod(1 + r) - 1)}


def show(rows: list[dict], title: str) -> None:
    print(f"\n{title}")
    print("-" * 96)
    print(f"{'组合':<12}{'累计%':>11}{'年化%':>10}{'MDD%':>9}{'夏普':>8}"
          f"{'波动%':>8}{'Calmar':>9}")
    for r in rows:
        print(f"{r['tag']:<12}{r['total'] * 100:>+11.1f}{r['ann'] * 100:>+10.2f}"
              f"{r['mdd'] * 100:>9.2f}{r['sharpe']:>8.2f}{r['vol'] * 100:>8.1f}"
              f"{r['calmar']:>9.2f}")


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

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    retx = np.zeros_like(ret)
    retx[:-1] = np.nan_to_num(ret[1:], nan=0.0)
    adv = adv_from_qv(qv, n_d)

    ma200 = rolling_ma(mkt, 200)
    ma_ok = np.array([np.isfinite(ma200[t]) and mkt[t] > ma200[t] for t in range(n_d)])

    Wm = build_wmatrix(STRATEGIES["mom20"], close, qv, adv, ret)
    Wr = build_wmatrix(STRATEGIES["rev5"], close, qv, adv, ret)
    nm, nr = daily_net(Wm, retx), daily_net(Wr, retx)

    # 状态切换：t 日按 t 日收盘判定，仓位在 t+1 兑现
    sw = np.where(np.r_[ma_ok[1:], False], nm, nr)
    sw[~np.isfinite(sw)] = 0.0

    btc_ret = np.nan_to_num(ret[:, bi], nan=0.0)
    tb = np.full(n_d, 0.04 / 365)

    ds = dates
    oos = np.array([x >= W_OOS for x in ds])
    dev = np.array([(x >= W_DEV) & (x < W_OOS) for x in ds])
    yrs = np.array([x[:4] for x in ds])
    s_dev, s_oos = int(np.argmax(dev)), int(np.argmax(oos))

    print("=" * 100)
    print("状态切换组合   开发段(规则未见过) 2020-01→2023-12   检验段 2024-01→2026-10")
    print(f"BTC>MA200 占比：开发段 {ma_ok[dev].mean() * 100:.1f}%"
          f"   检验段 {ma_ok[oos].mean() * 100:.1f}%")
    print("=" * 100)

    blocks = {}
    for wtag, mask, st in (("开发段 20-23", dev, s_dev), ("检验段 24-26", oos, s_oos)):
        rows = [
            stats("SWITCH", sw[mask]),
            stats("SWITCH_D", disciplined(sw, ma_ok)[mask]),
            stats("MOM_ONLY", nm[mask]),
            stats("REV_ONLY", nr[mask]),
            stats("BTC_BH", btc_ret[mask]),
            stats("TBIL", tb[mask]),
        ]
        show(rows, f"[{wtag}]")
        blocks[wtag] = {r["tag"]: r for r in rows}

    # 逐年
    print("\n逐年（SWITCH / SWITCH_D / BTC）：")
    print("-" * 70)
    swd = disciplined(sw, ma_ok)
    for y in sorted(set(yrs[dev | oos])):
        m = (yrs == y) & (dev | oos)
        print(f"  {y}  SWITCH {ann(sw[m]) * 100:>+8.1f}%   "
              f"SWITCH_D {ann(swd[m]) * 100:>+8.1f}%   "
              f"BTC {ann(btc_ret[m]) * 100:>+8.1f}%   "
              f"MA200上方 {ma_ok[m].mean() * 100:.0f}%")

    # t-1 稳健性
    print("\n[t-1 检验] 状态判定整体延后一天")
    print("-" * 70)
    ma_lag = np.r_[False, ma_ok[:-1]]
    sw_lag = np.where(np.r_[ma_lag[1:], False], nm, nr)
    for wtag, mask in (("开发段", dev), ("检验段", oos)):
        a = ann(sw[mask])
        b = ann(sw_lag[mask])
        print(f"  {wtag}  SWITCH {a * 100:+.2f}%  →  t-1 {b * 100:+.2f}%"
              f"   {'保持为正' if b > 0 else '转负'}")
    blocks["t-1"] = {"dev": {"ann": ann(sw_lag[dev]), "mdd": mdd(sw_lag[dev])},
                     "oos": {"ann": ann(sw_lag[oos]), "mdd": mdd(sw_lag[oos])}}

    # 判定
    dev_r, oos_r = blocks["开发段 20-23"], blocks["检验段 24-26"]
    c1 = dev_r["SWITCH"]["ann"] > dev_r["BTC_BH"]["ann"]
    c2 = dev_r["SWITCH"]["mdd"] > dev_r["BTC_BH"]["mdd"]
    c3 = (dev_r["SWITCH"]["ann"] > 0) and (oos_r["SWITCH"]["ann"] > 0)
    c4 = (oos_r["SWITCH_D"]["mdd"] > oos_r["SWITCH"]["mdd"]
          and oos_r["SWITCH_D"]["calmar"] > oos_r["SWITCH"]["calmar"])
    print("\n" + "=" * 100)
    print("判定")
    print("-" * 100)
    print(f"  [{'✓' if c1 else '✗'}] 开发段年化 {dev_r['SWITCH']['ann'] * 100:+.1f}% "
          f"> BTC {dev_r['BTC_BH']['ann'] * 100:+.1f}%")
    print(f"  [{'✓' if c2 else '✗'}] 开发段 MDD {dev_r['SWITCH']['mdd'] * 100:.1f}% "
          f"优于 BTC {dev_r['BTC_BH']['mdd'] * 100:.1f}%")
    print(f"  [{'✓' if c3 else '✗'}] 两段年化均为正")
    print(f"  [{'✓' if c4 else '✗'}] 纪律层在检验段降 MDD 且提 Calmar（加分项）")
    verdict = "PASS" if (c1 and c2 and c3) else "FAIL"
    print(f"\n  → {verdict}")
    if not c1:
        print("  说明：状态切换在两个窗口的相对优势不一致，"
              "这条规则的身份是「在 2024–2026 上挑出来的形态」，不能当发现。")

    out = {"windows": blocks,
           "checks": {"c1_dev_gt_bh": bool(c1), "c2_dev_mdd": bool(c2),
                      "c3_both_pos": bool(c3), "c4_discipline": bool(c4)},
           "verdict": verdict}
    p = HERE.parents[1] / "_out" / "A17_regime_switch_portfolio.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=float),
                 encoding="utf-8")
    print("written", p)


if __name__ == "__main__":
    main()