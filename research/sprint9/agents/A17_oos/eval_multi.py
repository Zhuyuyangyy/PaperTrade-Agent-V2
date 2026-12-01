"""A17 · 多策略并行样本外回放：同一份行情，五个策略同时跑。

## 为什么是"回放"而不是"实盘"

样本外只有 2026-11 之后约 30 个交易日。这 30 天已经完全落在
A16 研究期（2020-01 → 2026-10）之外，任何参数都没见过它。
在这个窗口上逐日回放，得到的数字**该叫样本外**，不该叫回测，
更不该叫实盘——因为没有撮合延迟、没有拒单、没有真实盘口。

实盘那一层在 `live_paper.py`，它只能向前跑，跑一天有一天。
两者不是替代关系：回放先回答"策略方向对不对"，实盘再回答
"这个方向在手续费和最小名义额下还剩多少"。

## 五个策略，全部来自 A16，没有新造

| 代号 | 信号 | 来源 | A16 全样本净（$1M 档） |
|---|---|---|---|
| rev1 | −r_{t−1}，层内两端 30% | H9-01 | −4.35bp |
| rev5 | −(c_t/c_{t−5}−1) | H9-01 | −2.31bp |
| mom20 | c_t/c_{t−20}−1 | H9-01 | −0.56bp |
| liq_tilt | 无信号，低流动性层全多 / 高流动性层全空 | H9-02 | +11.04bp（$1M）→ −8.07bp（$30M） |
| rev1_f | rev1 + 资金费拖累 | H9-05 | 反转族再降 0.14–0.58bp |

**rev1_f 在样本外不给数字**：资金费要逐标的逐月拉，
200 标的 × 3 个月＝600 次请求，与本轮"先看方向"的目的不成比例。
它的全样本结论已经是确定性的坏消息，不必在 30 天上再确认一次。
表中会显式标 `not_run`，不留空白让人误读成 0。

## 一条纪律

所有策略共用**同一套分层、同一个流动性闸门、同一个成本假设**。
只要有一个策略用了更宽松的样本，横向对比就是假的。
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
EVAL_START_MS = 1793491200000        # 2026-11-01 00:00 UTC
WARM = 21                            # 20 日均额 + 1 日信号


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------

def nw_t(x, lag: int = 5) -> float:
    """Newey-West t 值。30 天样本下它只是"别把噪声当信号"的护栏。"""
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = x.size
    if n < 8:
        return float("nan")
    m = x.mean()
    d = x - m
    s = (d @ d) / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2.0 * (1.0 - k / (lag + 1.0)) * (d[k:] @ d[:-k]) / n
    return float(m / np.sqrt(max(s, 1e-18) / n))


def boot_ci(x, block: int = 5, nb: int = 4000, seed: int = 23):
    """块自助。30 天用 block=5（6 个块），CI 必然很宽——这就是诚实的结果。"""
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = x.size
    if n < block * 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    k = int(np.ceil(n / block))
    st = rng.integers(0, n - block, size=(nb, k))
    off = np.arange(block)
    means = np.empty(nb)
    for i in range(nb):
        idx = (st[i][:, None] + off).ravel()[:n]
        means[i] = x[idx].mean()
    return float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))


# --------------------------------------------------------------------------
# 面板
# --------------------------------------------------------------------------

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
            i = di.get(r[0])
            if i is None:
                continue
            close[i, j] = r[4]
            qv[i, j] = r[5]
    return np.array(days), np.array(syms), close, qv


# --------------------------------------------------------------------------
# 权重构造：五个策略共用这一段，只有 sig / sign / static 不同
# --------------------------------------------------------------------------

def build_weights(sig, adv, qv_t, ret_next, sig_sign: int,
                  static: bool) -> np.ndarray | None:
    """按 20 日均额三分层，层内构造多空权重。

    ## 排序永远不带 sign

    A16 踩过的坑：把 sign 乘进信号再排序，收益恰为 0 的标的在
    `argsort(x)` 与 `argsort(-x)` 中次序相同，同一标的会同时进多头和空头
    （实测 max|w_long + w_short| = 0.015）。所以这里固定「值升序、并列按下标升序」，
    sign 只决定取哪一端。

    ## static=True 时 sig 被忽略

    纯流动性倾斜不看信号：低流动性层全做多、高流动性层全做空。
    它的成本极低（换手 0.09），因为成员几乎不变——这也正是它可疑的原因。

    ## 分层的过滤顺序必须与 A16 一致

    A16 先用「adv 有限 + qv 过闸 + 次日收益有限」筛出全体，**在这个全体上**
    算三分位切点；然后进入每一层，再剔除该层里信号为 NaN 的标的。
    如果反过来——先剔掉信号 NaN 再算切点——切点会随信号缺失率漂移，
    层成员随之改变。实测这个顺序差异让 rev5 从 −2.31bp 变成 −1.61bp，
    而 A16 的原始数字根本复现不出来。
    """
    ok = np.isfinite(adv) & (qv_t >= MIN_QV) & np.isfinite(ret_next)
    idx = np.where(ok)[0]
    if idx.size < 60:                    # A16 门槛是 60，不是 30
        return None

    cuts = np.quantile(adv[idx], [1.0 / 3.0, 2.0 / 3.0])
    lay = np.digitize(adv[idx], cuts)

    w = np.zeros(adv.size, dtype=float)
    used = 0
    for L in range(3):
        sel = idx[lay == L]
        if sel.size < 20:
            continue
        if static:
            # 低流动性层全多、高流动性层全空，中间层不动
            if L == 0:
                w[sel] += 1.0 / sel.size
                used += 1
            elif L == 2:
                w[sel] -= 1.0 / sel.size
                used += 1
            continue

        v = sig[sel]
        good = np.isfinite(v)
        so, v = sel[good], v[good]
        if so.size < 20:
            continue
        k = max(2, int(so.size * 0.3))
        order = np.lexsort((so, v))       # 值升序、并列按下标升序
        if sig_sign > 0:
            longs, shorts = so[order[-k:]], so[order[:k]]
        else:
            longs, shorts = so[order[:k]], so[order[-k:]]
        w[longs] += 1.0 / (longs.size * 3.0)
        w[shorts] -= 1.0 / (shorts.size * 3.0)
        used += 1

    return w if used else None


# --------------------------------------------------------------------------
# 回放
# --------------------------------------------------------------------------

def run(name: str, cfg: dict, close, qv, adv, ret, days, ds) -> dict:
    n_d, n_s = close.shape
    lb, sign, static = cfg["lookback"], cfg["sign"], cfg.get("static", False)

    gross = np.full(n_d, np.nan)
    turn = np.full(n_d, np.nan)
    legs = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    daily = []

    for t in range(max(22, lb + 1), n_d - 1):
        if static:
            sig = None
        elif lb == 1:
            # **不取负号**。rev1 的"反转"由 build_weights 里的 sign<0
            # 决定取哪一端（买最弱、卖最强），这里再取负号会变成双层取反，
            # 结果 rev1 与 mom1 同向，镜像自检立刻炸（实测 2853bp）。
            sig = ret[t - 1]
        else:
            base = close[t - lb]
            with np.errstate(divide="ignore", invalid="ignore"):
                sig = close[t] / base - 1.0
        # **不要额外截断**。A16 的口径是：lb=1 用已截断的日收益，
        # lb>1 直接用未截断的比值。加一个 ±300% 的上限会改掉极端样本的
        # 排序——mom20 实测从 +1.24bp 掉到 +0.72bp，复现就断了。

        w = build_weights(sig, adv[t], qv[t], ret[t + 1],
                          +1 if sign > 0 else -1, static)
        if w is None:
            continue

        g = float(np.nansum(w * ret[t + 1]))
        tn = float(np.abs(w - prev).sum()) / 2.0
        gross[t] = g
        turn[t] = tn
        legs[t] = float((w != 0).sum())
        prev = w

        if days[t] >= EVAL_START_MS:
            daily.append({
                "date": ds[t],
                "gross_bp": round(g * 1e4, 3),
                "turnover": round(tn, 4),
                "cost_bp": round(tn * COST_ONE_WAY * 1e4, 3),
                "net_bp": round((g - tn * COST_ONE_WAY) * 1e4, 3),
                "legs": int((w != 0).sum()),
            })

    m = np.isfinite(gross) & (days >= EVAL_START_MS)
    gv, tv = gross[m], turn[m]
    net = gv - tv * COST_ONE_WAY
    if net.size == 0:
        return {"name": name, "status": "NO_DATA", "n_days": 0}

    lo, hi = boot_ci(net)
    return {
        "name": name,
        "status": "OK",
        "signal": cfg["desc"],
        "n_eval_days": int(m.sum()),
        "gross_bp": round(float(gv.mean()) * 1e4, 3),
        "cost_bp": round(float((tv * COST_ONE_WAY).mean()) * 1e4, 3),
        "net_bp": round(float(net.mean()) * 1e4, 3),
        "net_t_nw": round(nw_t(net), 2),
        "net_ci95_bp": [round(lo * 1e4, 3), round(hi * 1e4, 3)],
        "avg_turnover": round(float(tv.mean()), 4),
        "hit_rate": round(float((net > 0).mean()), 4),
        "avg_legs": round(float(np.nanmean(legs[m])), 1),
        "window_return_pct": round(float(np.nansum(net)) * 100.0, 3),
        "backtest_ref_bp": cfg["ref"],
        "daily": daily,
    }


STRATEGIES = {
    "rev1": {"lookback": 1, "sign": -1, "ref": -4.35,
             "desc": "1 日反转：层内取昨日跌最多做多、涨最多做空"},
    "rev5": {"lookback": 5, "sign": -1, "ref": -2.31,
             "desc": "5 日反转：层内取 5 日最弱做多、最强做空"},
    "mom20": {"lookback": 20, "sign": +1, "ref": -0.56,
              "desc": "20 日动量：层内取最强做多、最弱做空"},
    "liq_tilt": {"lookback": 1, "sign": -1, "static": True, "ref": 11.04,
                 "desc": "纯流动性倾斜：低流动性层全多、高流动性层全空，不看信号"},
}


def main() -> None:
    days, syms, close, qv = load_panel()
    n_d, n_s = close.shape
    import datetime as dt
    ds = [dt.datetime.utcfromtimestamp(d / 1000).date().isoformat() for d in days]
    print(f"面板 {n_d} 天 × {n_s} 标的   {ds[0]} .. {ds[-1]}", flush=True)
    oos = [d for d, m in zip(ds, days) if m >= EVAL_START_MS]
    print(f"样本外窗口 {oos[0]} .. {oos[-1]}（{len(oos)} 天）", flush=True)
    if len(oos) < 10:
        print("!! 样本外天数不足 10，任何结论都不可用", flush=True)

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)

    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(20, n_d):
        adv[t] = np.nanmean(logq[t - 20:t], axis=0)

    results = []
    for name, cfg in STRATEGIES.items():
        r = run(name, cfg, close, qv, adv, ret, days, ds)
        results.append(r)
        print(f"  {name:9s} {r.get('status')}  net {r.get('net_bp')}bp  "
              f"t {r.get('net_t_nw')}", flush=True)

    # 显式记录"没有跑"的，不留空白
    results.append({
        "name": "rev1_f", "status": "not_run", "ref_bp": "-0.14 ~ -0.58 相对 rev1",
        "reason": ("资金费需逐标的逐月拉取（200×3=600 请求），且 A16 已确定"
                   "反转族因资金费再降 0.14–0.58bp。样本外不重复确认。"),
    })

    tab = [
        {"策略": r["name"],
         "净收益 bp/日": r.get("net_bp", "—"),
         "t(NW)": r.get("net_t_nw", "—"),
         "95%CI": (f"[{r['net_ci95_bp'][0]}, {r['net_ci95_bp'][1]}]"
                   if r.get("net_ci95_bp") else "—"),
         "毛收益": r.get("gross_bp", "—"),
         "成本": r.get("cost_bp", "—"),
         "换手": r.get("avg_turnover", "—"),
         "窗口累计%": r.get("window_return_pct", "—"),
         "A16 参照": r.get("backtest_ref_bp", r.get("ref_bp", "—"))}
        for r in results
    ]

    out = {
        "panel": {"days": int(n_d), "symbols": int(n_s),
                  "first": ds[0], "last": ds[-1]},
        "oos_window": {"start": oos[0] if oos else None,
                       "end": oos[-1] if oos else None, "days": len(oos)},
        "settings": {"cost_one_way": COST_ONE_WAY, "min_qv": MIN_QV,
                     "layers": 3, "within_frac": 0.3, "warm": WARM},
        "caveat": ("样本外约 30 个交易日，块自助 CI 极宽。本表只用于判断"
                   "方向与成本结构，不能作为显著性结论。"),
        "table": tab,
        "strategies": results,
    }
    OUT.mkdir(exist_ok=True)
    p = OUT / "A17_multi_oos.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n" + "=" * 96)
    print(f"{'策略':<10}{'净bp/日':>9}{'t(NW)':>8}{'毛':>9}{'成本':>7}"
          f"{'换手':>7}{'累计%':>9}   95%CI")
    print("-" * 96)
    for r in results:
        if r.get("status") != "OK":
            print(f"{r['name']:<10}{'—':>9}{'—':>8}   {r['status']}")
            continue
        print(f"{r['name']:<10}{r['net_bp']:>9.2f}{r['net_t_nw']:>8.2f}"
              f"{r['gross_bp']:>9.2f}{r['cost_bp']:>7.2f}"
              f"{r['avg_turnover']:>7.3f}{r['window_return_pct']:>9.2f}"
              f"   [{r['net_ci95_bp'][0]:.2f}, {r['net_ci95_bp'][1]:.2f}]")
    print("=" * 96)
    print("written", p)


if __name__ == "__main__":
    main()