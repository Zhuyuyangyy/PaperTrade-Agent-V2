"""regime 效应是不是 beta 的别名？——三个反驳检验。

## 怀疑的来源

`regime_classifier_test.py` 给出近乎完美的一致性：

    mom20  趋势环境 +47.91%   震荡环境 -43.02%
    rev5   趋势环境 -22.56%   震荡环境 +37.64%

但 mom20 是**全市场**动量。BTC 上涨时，绝大多数币也在涨，
mom20 自然赚钱——这不是"识别了市场状态"，只是**持有 beta**。
如果是这样，「200 日线过滤器」的全部功劳就是把 beta 暴露关掉，
和「模型更聪明」毫无关系。

必须把 beta 剥出来。

## 三个检验

### 1. 相关性：mom20 与 rev5 是不是同一个自由度

若 corr(mom20, rev5) ≈ -1，那两个"独立命中"其实只有一个信息，
三元一致性的说服力要按一半算。

### 2. 全市场收益 vs BTC 作 regime 定义

把 regime 从"BTC > MA200"换成"**等权全市场指数** > MA200"。
若前者有效而后者无效，说明 regime 捕捉的是 BTC 特有的东西，
而非"加密市场整体状态"。反之则说明这是市场级效应，更可信。

### 3. beta 中性化后还剩多少

用滚动 60 日回归把每个策略对**等权市场收益**的 beta 剥掉：

    r_neutral = r - beta * r_market

再看 regime 分组差是否仍然存在。若归零，则「纪律层有效」= 「beta 择时」，
这个说法本身没错，但它不是"策略变强"，只是"有时不持有 beta"。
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
from eval_multi import COST_ONE_WAY, STRATEGIES  # noqa: E402

OOS_START = "2024-01-01"
BETA_WIN = 60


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


def main() -> None:
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    close = d["close"].astype(float)
    qv = d["qv"].astype(float)
    close = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    n_d, n_s = close.shape
    bi = syms.index("BTCUSDT")
    mkt = close[:, bi]

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    retx = np.zeros_like(ret)
    retx[:-1] = np.nan_to_num(ret[1:], nan=0.0)
    adv = adv_from_qv(qv, n_d)

    oos = np.array([x >= OOS_START for x in dates])
    yrs = np.array([x[:4] for x in dates])
    start = int(np.argmax(oos))

    # 等权全市场收益（剔除 BTC 自身，避免定义与策略重叠）
    eqw = np.nanmean(np.where(np.isfinite(ret) & (np.arange(n_s) != bi), ret, np.nan),
                     axis=1)
    eqw = np.nan_to_num(eqw, nan=0.0)

    ma_btc = rolling_ma(mkt, 200)
    ma_eqw = rolling_ma(np.nan_to_num(mkt / mkt[0], nan=np.nan), 200)
    # 等权指数：累乘后做均线
    idx = np.nancumprod(1 + eqw)
    ma_idx = rolling_ma(idx, 200)

    above_btc = np.array([np.isfinite(ma_btc[t]) and mkt[t] > ma_btc[t]
                          for t in range(n_d)])
    above_idx = np.array([np.isfinite(ma_idx[t]) and idx[t] > ma_idx[t]
                          for t in range(n_d)])
    print("=" * 100)
    print(f"beta 归因检验   样本外 {dates[start]} → {dates[-1]}")
    print("=" * 100)
    print(f"BTC>MA200 与 等权指数>MA200 的一致率 "
          f"{np.mean(above_btc[start:] == above_idx[start:]) * 100:.1f}%")

    nets = {}
    for name in ("mom20", "rev5", "liq_tilt"):
        W = build_wmatrix(STRATEGIES[name], close, qv, adv, ret)
        nets[name] = daily_net(W, retx)

    # ---- 检验 1：相关性 ----
    print("\n[检验 1] 日收益相关性（样本外）")
    print("-" * 100)
    a, b = nets["mom20"][start:], nets["rev5"][start:]
    corr = float(np.corrcoef(a, b)[0, 1])
    print(f"  corr(mom20, rev5) = {corr:+.4f}")
    for name, net in nets.items():
        print(f"  corr({name:<9}, 等权市场) = "
              f"{np.corrcoef(net[start:], eqw[start:])[0, 1]:+.4f}")
    print(f"  → {'两者高度镜像，几乎同一自由度' if corr < -0.8 else '两者相对独立'}")

    # ---- 检验 2：换 regime 定义 ----
    print("\n[检验 2] regime 定义换成等权全市场指数")
    print("-" * 100)
    print(f"{'策略':<10}{'定义':<18}{'线上年化':>12}{'线下年化':>12}{'差pp':>10}")
    res2 = {}
    for name, net in nets.items():
        for tag, ab in (("BTC>MA200", above_btc), ("等权>MA200", above_idx)):
            u, v = net[start:][ab[start:]], net[start:][~ab[start:]]
            diff = (ann(u) - ann(v)) * 100
            res2[f"{name}|{tag}"] = {"up": ann(u), "dn": ann(v), "diff": diff}
            print(f"{name:<10}{tag:<18}{ann(u) * 100:>+11.2f}%"
                  f"{ann(v) * 100:>+11.2f}%{diff:>+9.2f}")

    # ---- 检验 3：beta 中性化 ----
    print("\n[检验 3] 剥掉等权市场 beta 后，regime 分组差还剩多少")
    print("-" * 100)
    res3 = {}
    print(f"{'策略':<10}{'原Δpp':>10}{'中性化Δpp':>12}{'保留比例':>10}  beta均值")
    for name, net in nets.items():
        beta = np.full(n_d, np.nan)
        for t in range(BETA_WIN, n_d):
            xs = eqw[t - BETA_WIN:t]
            ys = net[t - BETA_WIN:t]
            vx = xs.var()
            beta[t] = (np.cov(xs, ys)[0, 1] / vx) if vx > 0 else 0.0
        beta = np.nan_to_num(beta, nan=0.0)
        neu = net - beta * eqw
        u, v = net[start:][above_btc[start:]], net[start:][~above_btc[start:]]
        d0 = ann(u) - ann(v)
        u2, v2 = neu[start:][above_btc[start:]], neu[start:][~above_btc[start:]]
        d1 = ann(u2) - ann(v2)
        keep = float(d1 / d0) if d0 != 0 else float("nan")
        res3[name] = {"d_raw": d0, "d_neutral": d1, "keep": keep,
                      "beta_mean": float(np.nanmean(beta[start:])),
                      "ann_neutral": ann(neu[start:]), "mdd_neutral": mdd(neu[start:])}
        print(f"{name:<10}{d0 * 100:>+10.2f}{d1 * 100:>+12.2f}"
              f"{keep * 100:>9.1f}%{np.nanmean(beta[start:]):>9.2f}")

    print("\n  中性化后的绝对表现：")
    for name, r in res3.items():
        print(f"    {name:<10} 年化 {r['ann_neutral'] * 100:>+8.2f}%   "
              f"MDD {r['mdd_neutral'] * 100:>7.2f}%")

    out = {"corr": {"mom_rev": corr,
                    **{k: float(np.corrcoef(v[start:], eqw[start:])[0, 1])
                       for k, v in nets.items()}},
           "regime_def": res2, "beta_neutral": res3}
    p = HERE.parents[1] / "_out" / "A17_beta_attribution.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=float),
                 encoding="utf-8")
    print("\nwritten", p)


if __name__ == "__main__":
    main()