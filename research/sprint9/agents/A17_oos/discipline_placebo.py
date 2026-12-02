"""REG 过滤器的安慰剂检验：它是真的在识别熊市，还是只是"少持仓"撞对了？

## 为什么必须做这一步

`discipline_generality.py` 里 mom20 加 200 日均线过滤器后，
年化 +2.21% → +26.59%、MDD -40.09% → -27.35%。这个幅度好到不可信。

两种可能：
- (A) 过滤器真的识别了「BTC 在 200 日线下方 = 山寨动量会崩」这个状态
- (B) 它只是让账户平均仓位从 1.00 降到 0.61，
      而降仓本身在这段样本里刚好躲开了亏损期

区分方法：构造一批**同样降仓、但降仓时点随机**的对照组。
如果 REG 的表现落在随机组的分布之外，是 (A)；如果落在里面，是 (B)。

## 三个检验

1. **等波动对照**：把 RAW 整体缩放到与 REG 相同的已实现波动，
   再比年化与 MDD。剥离「降杠杆」这个混杂因素后还剩多少。
2. **随机空仓安慰剂**：按 REG 的实际空仓天数，随机挑同样多的交易日空仓
   （块状抽取以保留持续性），跑 2000 次，看 REG 的 ΔMDD 在分布里的分位。
3. **错位 200 日线**：把 200 日均线换成 50/100/300 日，
   以及把过滤器方向反过来（线下方才持仓）。真信号应该只在一个合理邻域内有效，
   且方向不能反过来也好。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from discipline_generality import (COST_ONE_WAY, PANEL, STRATEGIES,  # noqa: E402
                                   adv_from_qv, ann, build_wmatrix, mdd,
                                   sharpe, vol)

OOS_START = "2024-01-01"
N_PLACEBO = 2000
BLOCK = 10


def equal_vol(r: np.ndarray, target: float) -> np.ndarray:
    """把日收益整体缩放到目标年化波动（线性缩放，成本近似同比例）。"""
    v = vol(r)
    if not np.isfinite(v) or v <= 0:
        return r
    return r * (target / v)


def run_scale(W, retx, scales) -> np.ndarray:
    """给定逐日缩放向量，算净收益。成本按权重变动计，缩放会同时缩成本。"""
    n_d = W.shape[0]
    net = np.zeros(n_d)
    prev = np.zeros(W.shape[1])
    for t in range(n_d):
        w = W[t].astype(float) * scales[t]
        g = float(np.nansum(w * retx[t]))
        turn = float(np.abs(w - prev).sum()) / 2.0
        net[t] = g - turn * COST_ONE_WAY
        prev = w
    return net


def regime_scale(mkt, ma, t: int, shift: int = 0) -> float:
    i = t - shift
    if i < 0 or not np.isfinite(ma[i]):
        return 1.0
    return 1.0 if mkt[i] > ma[i] else 0.0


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

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    retx = np.zeros_like(ret)
    retx[:-1] = np.nan_to_num(ret[1:], nan=0.0)

    adv = adv_from_qv(qv, n_d)

    oos = np.array([x >= OOS_START for x in dates])
    yrs = np.array([x[:4] for x in dates])
    start = int(np.argmax(oos))

    ma200 = rolling_ma(mkt, 200)
    out = {}

    for name in ("mom20", "rev5", "liq_tilt"):
        cfg = STRATEGIES[name]
        W = build_wmatrix(cfg, close, qv, adv, ret)
        base_scale = np.ones(n_d)
        raw = run_scale(W, retx, base_scale)
        reg_s = np.array([regime_scale(mkt, ma200, t) for t in range(n_d)])
        reg = run_scale(W, retx, reg_s)

        raw_o, reg_o = raw[start:], reg[start:]
        duty = 1.0 - float(np.mean(reg_s[start:]))
        eqv = equal_vol(raw_o, vol(reg_o))

        print("=" * 100)
        print(f"▸ {name}   空仓比例 {duty * 100:.1f}%   样本外 {int(oos.sum())} 日")
        print("-" * 100)
        print(f"{'版本':<24}{'年化%':>9}{'MDD%':>9}{'夏普':>8}{'波动%':>8}")
        for tag, r in (("RAW", raw_o), ("RAW 等波动缩放", eqv),
                       ("REG（200日线）", reg_o)):
            print(f"{tag:<24}{ann(r) * 100:>+9.2f}{mdd(r) * 100:>9.2f}"
                  f"{sharpe(r):>8.2f}{vol(r) * 100:>8.1f}")

        # ---- 安慰剂：随机空仓同样天数 ----
        rng = np.random.default_rng(20261202)
        n_oos = int(oos.sum())
        n_flat = int(round(duty * n_oos))
        raw_ann, raw_mdd = ann(raw_o), mdd(raw_o)
        d_mdd_obs = (mdd(reg_o) - raw_mdd) * 100
        d_ann_obs = (ann(reg_o) - raw_ann) * 100
        p_mdd, p_ann = [], []
        for _ in range(N_PLACEBO):
            s = np.ones(n_d)
            # 块状随机空仓，保留持续性（REG 的空仓是连续成段的）
            blocks = int(np.ceil(n_flat / BLOCK))
            chosen = rng.integers(0, max(1, n_oos - BLOCK), size=blocks)
            idx = np.unique(np.concatenate([np.arange(c, c + BLOCK) for c in chosen]))
            idx = idx[:n_flat]
            s[start + idx] = 0.0
            r = run_scale(W, retx, s)[start:]
            p_mdd.append((mdd(r) - raw_mdd) * 100)
            p_ann.append((ann(r) - raw_ann) * 100)
        p_mdd, p_ann = np.array(p_mdd), np.array(p_ann)
        q_mdd = float((p_mdd < d_mdd_obs).mean())
        q_ann = float((p_ann < d_ann_obs).mean())
        print(f"\n  安慰剂（随机空仓 {n_flat} 日 × {N_PLACEBO} 次，块长 {BLOCK}）")
        print(f"    ΔMDD 实际 {d_mdd_obs:+.2f}pp   随机组中位 {np.median(p_mdd):+.2f}pp"
              f"   p95 {np.quantile(p_mdd, 0.95):+.2f}pp   分位 {q_mdd * 100:.1f}%")
        print(f"    Δ年化 实际 {d_ann_obs:+.2f}pp   随机组中位 {np.median(p_ann):+.2f}pp"
              f"   p95 {np.quantile(p_ann, 0.95):+.2f}pp   分位 {q_ann * 100:.1f}%")
        beat = (q_mdd > 0.95) and (q_ann > 0.95)
        print(f"    → {'通过：显著优于随机降仓' if beat else '不通过：与随机降仓不可区分'}")

        # ---- 错位均线 ----
        print("\n  均线参数与方向敏感性：")
        sens = {}
        for nma in (50, 100, 150, 200, 300):
            ma = rolling_ma(mkt, nma)
            for tag, inv in (("正向", False), ("反向", True)):
                s = np.array([regime_scale(mkt, ma, t) for t in range(n_d)])
                if inv:
                    s = 1.0 - s
                r = run_scale(W, retx, s)[start:]
                sens[f"MA{nma}_{tag}"] = {"ann": ann(r), "mdd": mdd(r),
                                          "sharpe": sharpe(r),
                                          "vol": vol(r)}
                print(f"    MA{nma:<4}{tag}  年化 {ann(r) * 100:>+8.2f}%  "
                      f"MDD {mdd(r) * 100:>7.2f}%  夏普 {sharpe(r):>6.2f}")

        out[name] = {
            "duty_cycle": duty,
            "raw": {"ann": raw_ann, "mdd": raw_mdd, "sharpe": sharpe(raw_o)},
            "reg": {"ann": ann(reg_o), "mdd": mdd(reg_o), "sharpe": sharpe(reg_o)},
            "equal_vol": {"ann": ann(eqv), "mdd": mdd(eqv), "sharpe": sharpe(eqv)},
            "placebo": {"d_mdd_obs": d_mdd_obs, "d_ann_obs": d_ann_obs,
                        "p_mdd": q_mdd, "p_ann": q_ann,
                        "med_mdd": float(np.median(p_mdd)),
                        "med_ann": float(np.median(p_ann)),
                        "p95_mdd": float(np.quantile(p_mdd, 0.95)),
                        "p95_ann": float(np.quantile(p_ann, 0.95)),
                        "pass": bool(beat)},
            "sensitivity": sens,
        }
        print()

    OUT = HERE.parents[1] / "_out" / "A17_discipline_placebo.json"
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=float),
                   encoding="utf-8")
    print("written", OUT)


if __name__ == "__main__":
    main()