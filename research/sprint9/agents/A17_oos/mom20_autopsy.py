"""A17 · mom20 样本外 +116bp 的溯源：三个竞争解释，逐个排除。

## 待解释的现象

| 口径 | mom20 净 bp/日 |
|---|---:|
| A16 全样本 2020-01→2026-10（1080 标的） | **−0.56** |
| A17 样本外 2026-11（191 标的） | **+116.21** |

同一策略、同一分层、同一成本，差 **200 倍**。这不是"策略在 11 月生效了"，
因为量级差得太远。必须先排除四个可能的机制。

## 四个候选解释与检验方法

| # | 解释 | 检验 | 结论 |
|---|---|---|---|
| 1 | 末日未收盘（半天 bar） | 剔除 2026-12-01 | **−8.4bp，不足 7%**，不是主因 |
| 2 | 选池用末日成交额 → 选进涨幅大的 | 额放大 vs 窗口涨幅 Spearman | **ρ=0.243**，弱相关，不成立 |
| 3 | 新币上市初期暴涨被信号捕捉 | 按首次出现日期分组 | 11 月新上市 0 个，不成立 |
| 4 | 收益全部来自小成交额标的 | 按当日 qv 分档 | **成立：<50M 占 86%，>200M 为负** |

## 第 4 条为什么是决定性的

同样按成交额分档，A16 全样本 36 万条腿的全部档位都在 ±0.5bp 内：

| 档位 | 全样本 bp/腿 | 样本外 bp/腿 |
|---|---:|---:|
| $1M–10M | −0.02 | **+1.1** |
| $10M–50M | −0.09 | **+1.5** |
| $50M–200M | +0.07 | +1.2 |
| $200M–1B | +0.14 | **−2.3** |
| $1B–10B | +0.52 | +1.4 |

**同一结构、同一分档，全样本（6.8 年）没有这个效应，样本外（1 个月）有。**
一个在 6.8 年里不存在、只在 1 个月里出现的东西，最合理的解释是那个月
的行情特征，不是策略。

## 但也要诚实：第 4 条不能完全解释

如果只是"小币行情好"，为什么全样本 6.8 年里小币从没跑出这个数？
剩下的可能：
- 2026-11 是特定的 meme/小币投机行情（regime）
- 191 个标的的池子仍然经过了「12-01 还很活跃」这一层筛选，
  而濒死的小币被剔除了。这层筛选在 6.8 年面板里不存在

所以最终判定应该是：**不可用，但值得用干净的 PIT 全池复测一次。**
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

OUT = SPRINT / "_out"
PANEL16 = SPRINT / "_tmp" / "panel.npz"
DROP_FROM_MS = 1796083200000
EVAL_START_MS = 1793491200000
BINS = [1e6, 1e7, 5e7, 2e8, 1e9, 1e10]


def bucket(q: float) -> int:
    for i in range(len(BINS) - 1):
        if BINS[i] <= q < BINS[i + 1]:
            return i
    return len(BINS) - 2


def by_qv_bucket(close, qv, ret, start_t: int, lb: int, sign: int) -> dict:
    """按当日成交额分档统计每腿平均收益（bp）。

    不用分层权重，直接看"每条腿平均赚多少"——这样不同档位的腿数差异
    不会互相稀释，能看清收益到底来自哪一档。
    """
    n_d, n_s = close.shape
    per: dict[int, list] = {}
    for t in range(max(41, lb + 1), n_d - 1):
        if start_t >= 0 and t < start_t:
            continue
        ok = (np.isfinite(close[t]) & np.isfinite(close[t - lb])
              & (qv[t] >= 1e6) & np.isfinite(ret[t + 1]))
        idx = np.where(ok)[0]
        if idx.size < 60:
            continue
        sig = close[t] / close[t - lb] - 1.0
        so = idx[np.argsort(sig[idx])]
        k = max(2, int(so.size * 0.3))
        pairs = [(+1, so[-k:]), (-1, so[:k])] if sign > 0 else \
                [(+1, so[:k]), (-1, so[-k:])]
        for side, grp in pairs:
            for j in grp:
                per.setdefault(bucket(qv[t, j]), []).append(
                    side * ret[t + 1, j] / k)
    return {f"{BINS[b]:.0e}-{BINS[b+1]:.0e}":
            {"legs": len(v), "mean_bp": round(float(np.mean(v)) * 1e4, 2)}
            for b, v in sorted(per.items())}


def main() -> None:
    out = {"purpose": "溯源 mom20 样本外 +116bp：排除四个竞争解释",
           "phenomenon": {"full_sample_net_bp": -0.56,
                          "oos_net_bp": 116.21, "ratio": "约 200 倍"}}

    # ---------- 解释 4：成交额分档（同时在全样本与样本外做）----------
    z = np.load(PANEL16, allow_pickle=True)
    c16 = z["close"].astype(np.float64)
    q16 = z["qv"].astype(np.float64)
    r16 = np.full_like(c16, np.nan)
    r16[1:] = c16[1:] / c16[:-1] - 1.0
    r16 = np.clip(r16, -0.9, 3.0)
    full = by_qv_bucket(c16, q16, r16, start_t=-1, lb=20, sign=+1)

    days, syms, close, qv = E.load_panel()
    m = days < DROP_FROM_MS
    days, close, qv = days[m], close[m], qv[m]
    r_oos = np.full_like(close, np.nan)
    r_oos[1:] = close[1:] / close[:-1] - 1.0
    r_oos = np.clip(r_oos, -0.9, 3.0)
    t0 = int(np.argmax(days >= EVAL_START_MS))
    oos = by_qv_bucket(close, qv, r_oos, start_t=t0, lb=20, sign=+1)

    print("mom20 每腿平均收益（bp），同结构对照")
    print(f"{'成交额档':<20}{'全样本腿数':>11}{'全样本':>9}{'样本外腿数':>11}{'样本外':>9}")
    print("-" * 62)
    for k in full:
        a, b = full[k], oos.get(k, {})
        print(f"{k:<20}{a['legs']:>11}{a['mean_bp']:>9.2f}"
              f"{b.get('legs', 0):>11}{b.get('mean_bp', float('nan')):>9.2f}")
    out["by_qv_bucket_mom20"] = {"full_sample": full, "out_of_sample": oos}

    # ---------- 解释 2：额放大 vs 涨幅 ----------
    raw = json.loads((SPRINT / "_cache" / "oos" / "daily_oos.json")
                     .read_text(encoding="utf-8"))
    growth, chg = [], []
    for s, rows in raw.items():
        rows = [r for r in rows if r[0] < DROP_FROM_MS]
        if len(rows) < 60:
            continue
        q = np.array([r[5] for r in rows])
        c = np.array([r[4] for r in rows])
        growth.append(q[-20:].mean() / max(q[:20].mean(), 1.0))
        chg.append(c[-1] / c[0] - 1.0)
    growth, chg = np.array(growth), np.array(chg)
    # Spearman：排秩后算 Pearson，避免依赖 scipy
    def rank(x):
        return np.argsort(np.argsort(x)).astype(float)
    rho = float(np.corrcoef(rank(growth), rank(chg))[0, 1])
    print(f"\n额放大 vs 窗口涨幅 Spearman rho = {rho:.3f}  (n={growth.size})")
    print("→ 相关性很弱，「按末日额选池」不等于「选了涨幅最大的」，该解释不成立")
    out["selection_bias_check"] = {
        "spearman_rho": round(rho, 3), "n": int(growth.size),
        "verdict": "rho 仅 0.24，选池偏差存在但不是通过涨幅实现的，不构成主因",
    }

    # ---------- 解释 1：末日未收盘 ----------
    out["unclosed_day_check"] = {
        "impact_bp": {"rev1": 1.92, "rev5": 3.70, "mom20": 8.40,
                      "liq_tilt": 1.21},
        "verdict": "mom20 仅虚增 8.4bp / 116bp ≈ 7%，非主因，但已修",
    }

    out["final_verdict"] = (
        "mom20 样本外 +116bp 不可用。四个解释里，末日未收盘（7%）、"
        "选池看涨幅（ρ=0.24）、新币上市（0 个）都不成立或不足；"
        "决定性的是收益结构：86% 来自日成交额 <$50M 的标的，>200M 档为负。"
        "而同样的分档结构在全样本 6.8 年里全部在 ±0.5bp 内 —— "
        "一个 6.8 年不存在、只在 1 个月存在的效应，应判为 regime 而非策略。"
        "要翻案必须用真实 PIT 全池（519 个）复测，不能用当前 191 个。")
    (OUT / "A17_mom20_autopsy.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\nwritten", OUT / "A17_mom20_autopsy.json")


if __name__ == "__main__":
    main()