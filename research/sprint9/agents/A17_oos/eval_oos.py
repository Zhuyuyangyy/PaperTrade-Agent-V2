"""A17 · 在真样本外（2026-11）上复算 A16 的 rev1 横截面。

## 口径必须与 A16 完全一致，否则不可比

| 项 | A16 设定 | 本脚本 |
|---|---|---|
| 信号 | rev1 = −r_{t−1}，层内排序取两端 | 同 |
| 分层 | 按 20 日均成交额三分层 | 同 |
| 层内取数 | 每层两端各 30% | 同 |
| 权重 | 三层等名义，层内多空各半 | 同 |
| 成本 | 单边 5bp（4bp 吃单 + 1bp 滑点） | 同 |
| 兑现 | t 日收盘信号，t+1 日收益 | 同 |
| 流动性闸门 | 当日 qv ≥ $1M | 同 |
| 资金费 | 单独计（A16 分两版报） | 单独计 |

## 与 A16 唯一的差别：样本

A16 用 2020-01 → 2026-10 的 **1080 标的**面板。
本脚本用 **2026-11-01 之后** 的实时行情，标的数取决于当日有成交的 crypto 永续。

**样本外只有 ~30 个交易日，统计功效极低。**
10 个交易日、每天 12bp 标准差的话，均值的标准误约 3.8bp，
任何结论都只能当方向性参考，不能当显著性结论。这里会如实报置信区间。

## 押注方向（写死，不许事后调整）

预期净收益 **为负**（A16: −4.35bp/日 @ $1M）。
- 复现负值 → 回测的失败判定在样本外成立
- 出现大幅正值 → **先怀疑执行模型或数据有问题**，不是发现 alpha
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
CACHE = SPRINT / "_cache" / "oos"
OUT = SPRINT / "_out"

COST_ONE_WAY = 5e-4
MIN_QV = 1e6
EVAL_START_MS = 1793491200000


def nw_t(x, lag=5):
    x = np.asarray(x)[np.isfinite(x)]
    n = x.size
    if n < 8:
        return float("nan")
    m, d = x.mean(), x - x.mean()
    s = (d @ d) / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2 * (1 - k / (lag + 1)) * (d[k:] @ d[:-k]) / n
    return float(m / np.sqrt(max(s, 1e-18) / n))


def boot_ci(x, block=5, nb=4000, seed=23):
    """样本只有 ~30 天，块长降到 5。CI 会很宽，这是诚实的结果。"""
    x = np.asarray(x)[np.isfinite(x)]
    n = x.size
    if n < block * 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    k = int(np.ceil(n / block))
    st = rng.integers(0, n - block, size=(nb, k))
    m = np.empty(nb)
    for i in range(nb):
        m[i] = x[(st[i][:, None] + np.arange(block)).ravel()[:n]].mean()
    return float(np.quantile(m, 0.025)), float(np.quantile(m, 0.975))


def load_panel():
    raw = json.loads((CACHE / "daily_oos.json").read_text(encoding="utf-8"))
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
    days, syms, close, qv = load_panel()
    n_d, n_s = close.shape
    import datetime as dt
    ds = [dt.datetime.utcfromtimestamp(d / 1000).date().isoformat() for d in days]
    print(f"面板 {n_d} 天 × {n_s} 标的   {ds[0]} .. {ds[-1]}", flush=True)

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1
    ret = np.clip(ret, -0.9, 3.0)

    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(20, n_d):
        adv[t] = np.nanmean(logq[t - 20:t], axis=0)

    # 信号：rev1 = -昨日收益（t 日收盘可得，t+1 兑现）
    sig = np.full_like(close, np.nan)
    sig[1:] = -ret[:-1]

    gross = np.full(n_d, np.nan)
    to = np.full(n_d, np.nan)
    nlong = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    detail = []

    for t in range(21, n_d - 1):
        a, s = adv[t], sig[t]
        ok = (np.isfinite(s) & np.isfinite(a) & (qv[t] >= MIN_QV)
              & np.isfinite(ret[t + 1]))
        if ok.sum() < 30:
            continue
        idx = np.where(ok)[0]
        cuts = np.quantile(a[idx], [1 / 3, 2 / 3])
        lay = np.digitize(a[idx], cuts)
        w = np.zeros(n_s)
        used = 0
        for L in range(3):
            sel = idx[lay == L]
            if sel.size < 20:
                continue
            sv = s[sel]
            good = np.isfinite(sv)
            so = sel[good]
            if so.size < 20:
                continue
            v = sv[good]
            k = max(2, int(so.size * 0.3))
            order = np.lexsort((so, v))
            longs, shorts = so[order[:k]], so[order[-k:]]
            w[longs] += 1 / (longs.size * 3)
            w[shorts] -= 1 / (shorts.size * 3)
            used += 1
        if used == 0:
            continue
        g = float(np.nansum(w * ret[t + 1]))
        turn = float(np.abs(w - prev).sum()) / 2
        gross[t] = g
        to[t] = turn
        nlong[t] = int((w > 0).sum())
        prev = w
        if days[t] >= EVAL_START_MS:
            detail.append({
                "date": ds[t], "gross_bp": round(g * 1e4, 3),
                "turnover": round(turn, 4),
                "cost_bp": round(turn * COST_ONE_WAY * 1e4, 3),
                "net_bp": round((g - turn * COST_ONE_WAY) * 1e4, 3),
                "n_legs": int((w != 0).sum()),
            })

    m = np.isfinite(gross) & (days >= EVAL_START_MS)
    gv, tv = gross[m], to[m]
    net = gv - tv * COST_ONE_WAY
    lo, hi = boot_ci(net)

    res = {
        "panel": {"days_total": int(n_d), "symbols": int(n_s),
                  "first": ds[0], "last": ds[-1]},
        "oos_window": {"start": "2026-11-01", "research_end": "2026-10-31"},
        "settings": {"cost_one_way": COST_ONE_WAY, "min_qv": MIN_QV,
                     "layers": 3, "within_frac": 0.3},
        "n_eval_days": int(m.sum()),
        "gross_bp": round(float(gv.mean()) * 1e4, 3),
        "cost_bp": round(float((tv * COST_ONE_WAY).mean()) * 1e4, 3),
        "net_bp": round(float(net.mean()) * 1e4, 3),
        "net_t_nw": round(nw_t(net), 2),
        "net_ci95_bp": [round(lo * 1e4, 3), round(hi * 1e4, 3)],
        "avg_turnover": round(float(tv.mean()), 4),
        "hit_rate": round(float((net > 0).mean()), 4),
        "avg_legs": round(float(np.nanmean(nlong[m])) * 2, 1),
        "total_return_pct": round(float(np.nansum(net)) * 100, 2),
        "expected_from_backtest_bp": -4.35,
        "verdict_note": (
            "样本外仅约 30 个交易日，统计功效极低，CI 会很宽。"
            "只能看方向是否与回测一致，不能据此宣称显著。"
        ),
        "daily": detail,
    }
    OUT.mkdir(exist_ok=True)
    p = OUT / "A17_oos_rev1.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in res.items() if k != "daily"},
                     ensure_ascii=False, indent=1))
    print("\n逐日：")
    for d in detail:
        print(f"  {d['date']}  gross {d['gross_bp']:+7.2f}  cost {d['cost_bp']:5.2f}  "
              f"net {d['net_bp']:+7.2f}bp  legs {d['n_legs']}")
    print("written", p)


if __name__ == "__main__":
    main()