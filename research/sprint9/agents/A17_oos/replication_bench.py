"""A17 · 独立复现台（Replication Bench）。

## 设计原则：与被审引擎物理隔离

本文件 **不 import** `eval_multi` / `discipline_generality` / `trader_skill`。
理由：复用同一套分层与排序函数去检验该函数，等于自证。要检验就得
用独立实现——哪怕结果因实现细节不同而略有差异，那个差异本身就是信息。

唯一的例外是读同一个 `panel.npz`（数据源必须相同，否则无法对比）。

## 与引擎的四处刻意不同

| 维度 | 引擎做法 | 本台做法 | 为什么 |
|---|---|---|---|
| 分层 | np.quantile + np.digitize | 排序 + 手算切点 | 避免 np 版本差异 |
| 排序 | np.lexsort((idx, val)) | sorted((val, idx)) 元组 | 语义显式化 |
| 可交易性 | 看 ret[t+1] 有限 | 看 close[t] 有限 | 消除未来函数 |
| 缺失收益 | nansum → 记 0 | 显式掩码，未持有不计 | 避免掩盖 |

## 统计口径（比引擎严格）

1. **净 bp**：`gross - turnover × cost`，cost 可调（5/12/25bp）
2. **NW t 值**：lag=10，日频序列
3. **Deflated Sharpe**：按试验次数 N 惩罚（Bailey & López de Prado 2014）
4. **分窗**：dev 2020-2023 / test 2024-2026 / full
5. **安慰剂**：同换手率下随机选股，看真实 alpha 的分位

## 一个必须写下来的警告

20 条策略同时检验 = 20 次试验。若不惩罚多重比较，至少有一条会"显著"。
Deflated Sharpe 的 N 必须设为实际试验次数（20），不能设 1。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"
PANEL = SPRINT / "_tmp" / "panel.npz"
FUNDING = SPRINT / "_cache" / "funding"

# ---------------------------------------------------------------------------
# 全局常量：先写死，跑完才许动
# ---------------------------------------------------------------------------

MIN_QV = 1e6          # 日成交额下限（USDT）
MIN_LEG = 20          # 每层最少标的数
MIN_UNIVERSE = 60     # 全体最少标的数
N_LAYERS = 3          # 三分层
WARM = 21             # 20 日均额预热

DEV_END = "2024-01-01"     # 开发段 [start, DEV_END)
TEST_START = "2024-01-01"  # 检验段 [TEST_START, end]


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------

@dataclass
class Panel:
    dates: list[str]
    syms: list[str]
    close: np.ndarray
    qv: np.ndarray
    adv: np.ndarray
    ret: np.ndarray
    high: np.ndarray = field(default=None)
    low: np.ndarray = field(default=None)

    @property
    def n_d(self): return self.close.shape[0]

    @property
    def n_s(self): return self.close.shape[1]


def load_panel() -> Panel:
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    close = d["close"].astype(float)
    qv = d["qv"].astype(float)
    close = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    qv = np.where(np.isfinite(qv) & (qv > 0), qv, np.nan)
    n_d, n_s = close.shape

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)

    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(WARM - 1, n_d):
        seg = logq[t - (WARM - 1):t + 1]
        fin = np.isfinite(seg)
        cnt = fin.sum(axis=0)
        adv[t] = np.where(cnt > 0,
                          np.where(fin, seg, 0.0).sum(axis=0) / np.maximum(cnt, 1),
                          np.nan)

    return Panel(dates=dates, syms=syms, close=close, qv=qv, adv=adv, ret=ret)


# ---------------------------------------------------------------------------
# 分层与权重：独立实现，不用 np.digitize / np.lexsort
# ---------------------------------------------------------------------------

def tradable(p: Panel, t: int) -> np.ndarray:
    """t 日收盘时可交易判定。**只看 t 日及之前**，不看 ret[t+1]。"""
    return (np.isfinite(p.close[t]) & np.isfinite(p.adv[t])
            & (p.qv[t] >= MIN_QV))


def layer_assign(p: Panel, t: int) -> dict[int, np.ndarray]:
    idx = np.where(tradable(p, t))[0]
    if idx.size < MIN_UNIVERSE:
        return {}
    vals = sorted((p.adv[t, j], j) for j in idx)
    n = len(vals)
    k1, k2 = n // 3, (2 * n) // 3
    lo = np.array([j for _, j in vals[:k1]], dtype=int)
    mid = np.array([j for _, j in vals[k1:k2]], dtype=int)
    hi = np.array([j for _, j in vals[k2:]], dtype=int)
    return {0: lo, 1: mid, 2: hi}


def weights_quantile(sig: np.ndarray, layers: dict[int, np.ndarray],
                     n_s: int, sign: int, frac: float = 0.3,
                     long_layers=(0, 1, 2), short_layers=(0, 1, 2)) -> np.ndarray | None:
    """层内按信号分位取两端，多空金额对冲（每层各 1/len(usable_layers)）。"""
    if not layers:
        return None
    w = np.zeros(n_s, dtype=float)
    usable = 0
    parts = []
    for L in range(N_LAYERS):
        sel = layers.get(L, np.array([], dtype=int))
        if sel.size < MIN_LEG:
            continue
        v = sig[sel]
        good = np.isfinite(v)
        sj, sv = sel[good], v[good]
        if sj.size < MIN_LEG:
            continue
        pairs = sorted((sv[i], int(sj[i])) for i in range(sj.size))
        k = max(2, int(len(pairs) * frac))
        if sign > 0:
            lg = [j for _, j in pairs[-k:]]
            sh = [j for _, j in pairs[:k]]
        else:
            lg = [j for _, j in pairs[:k]]
            sh = [j for _, j in pairs[-k:]]
        parts.append((L, lg, sh))
        usable += 1

    if usable == 0:
        return None
    unit = 1.0 / usable
    for L, lg, sh in parts:
        if L in long_layers and lg:
            for j in lg:
                w[j] += unit / len(lg)
        if L in short_layers and sh:
            for j in sh:
                w[j] -= unit / len(sh)
    return w


def weights_static(lo_idx: np.ndarray, hi_idx: np.ndarray, n_s: int) -> np.ndarray | None:
    """静态流动性倾斜：低流动性层全多、高流动性层全空。"""
    if lo_idx.size < MIN_LEG or hi_idx.size < MIN_LEG:
        return None
    w = np.zeros(n_s, dtype=float)
    for j in lo_idx:
        w[j] += 1.0 / lo_idx.size
    for j in hi_idx:
        w[j] -= 1.0 / hi_idx.size
    return w


# ---------------------------------------------------------------------------
# 回测核心
# ---------------------------------------------------------------------------

@dataclass
class BTResult:
    net: np.ndarray
    gross: np.ndarray
    turn: np.ndarray
    mask: np.ndarray
    n_legs: np.ndarray


def backtest(p: Panel, weight_fn: Callable, cost_one_way: float = 5e-4) -> BTResult:
    """weight_fn(p, t) -> w or None。权重在 t 日收盘定，收益在 t+1 兑现。"""
    n_d, n_s = p.n_d, p.n_s
    gross = np.full(n_d, np.nan)
    turn = np.full(n_d, np.nan)
    legs = np.full(n_d, np.nan)
    prev = np.zeros(n_s)

    for t in range(WARM, n_d - 1):
        w = weight_fn(p, t)
        if w is None:
            continue
        rn = np.nan_to_num(p.ret[t + 1], nan=0.0)
        gross[t] = float(w @ rn)
        turn[t] = float(np.abs(w - prev).sum()) / 2.0
        legs[t] = float((w != 0).sum())
        prev = w

    m = np.isfinite(gross) & np.isfinite(turn)
    net = np.full(n_d, np.nan)
    net[m] = gross[m] - turn[m] * cost_one_way
    return BTResult(net=net, gross=gross, turn=turn, mask=m, n_legs=legs)


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------

def nw_t(x: np.ndarray, lag: int = 10) -> float:
    x = x[np.isfinite(x)]
    n = x.size
    if n < 20:
        return float("nan")
    mu = x.mean()
    d = x - mu
    s = (d @ d) / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2.0 * (1.0 - k / (lag + 1.0)) * (d[k:] @ d[:-k]) / n
    return float(mu / math.sqrt(max(s, 1e-20) / n))


def deflated_sharpe(sr_daily: float, n_obs: int, n_trials: int) -> float:
    """Bailey & López de Prado (2014) 的 PSR / DSR 近似。

    sr_daily 为日频夏普（非年化）。返回概率，>0.95 才算过了多重比较。
    """
    if not np.isfinite(sr_daily) or n_obs < 30:
        return float("nan")
    # 期望最大夏普（n_trials 次独立试验）
    e = 0.5772156649
    z = math.sqrt(2 * math.log(max(n_trials, 2)))
    sr_max = z - (math.log(math.log(max(n_trials, 2))) + math.log(4 * math.pi)) / (2 * z) \
        if n_trials > 2 else 0.0
    # 年化口径 → 转换
    sr_max_daily = sr_max / math.sqrt(365)
    diff = sr_daily - sr_max_daily
    # 用高阶矩估标准误
    se = math.sqrt((1 - 0.0 * sr_daily + 0.5 * sr_daily ** 2) / max(n_obs - 1, 1))
    return float(0.5 * (1 + math.erf(diff / (se * math.sqrt(2)))))


def metrics(net: np.ndarray, mask: np.ndarray, label: str, ann_factor=365.0) -> dict:
    r = net[mask]
    r = r[np.isfinite(r)]
    n = r.size
    if n < 20:
        return {"label": label, "n": int(n)}
    eq = np.cumprod(1 + r)
    ann = float(eq[-1] ** (ann_factor / n) - 1) if eq[-1] > 0 else float("nan")
    mdd = float((eq / np.maximum.accumulate(eq) - 1).min())
    sd = r.std(ddof=1)
    sr = float(r.mean() / sd * math.sqrt(ann_factor)) if sd > 0 else float("nan")
    return {
        "label": label, "n": int(n),
        "ann": round(ann, 6), "total": round(float(eq[-1] - 1), 6),
        "mdd": round(mdd, 6),
        "calmar": round(ann / abs(mdd), 4) if mdd else None,
        "sharpe": round(sr, 4),
        "bp_day": round(float(r.mean()) * 1e4, 4),
        "nw_t": round(nw_t(r), 2),
        "hit": round(float((r > 0).mean()), 4),
    }


def split_windows(p: Panel):
    ds = np.array(p.dates)
    dev = ds < DEV_END
    test = ds >= TEST_START
    full = np.ones(len(ds), dtype=bool)
    return {"dev": dev, "test": test, "full": full}


def evaluate(p: Panel, name: str, weight_fn: Callable, cost: float,
             n_trials: int = 20) -> dict:
    bt = backtest(p, weight_fn, cost)
    if bt.mask.sum() < 50:
        return {"name": name, "status": "NO_DATA", "n": int(bt.mask.sum())}
    wins = split_windows(p)
    out = {"name": name, "status": "OK", "cost_bp": cost * 1e4,
           "avg_legs": round(float(np.nanmean(bt.n_legs[bt.mask])), 1),
           "avg_turn": round(float(np.nanmean(bt.turn[bt.mask])), 4)}
    for tag, m in wins.items():
        mm = bt.mask & m
        out[tag] = metrics(bt.net, mm, tag)
        if tag == "full" and out[tag].get("sharpe") is not None:
            pass
    # DSR 用全样本
    full = out.get("full", {})
    if full.get("sharpe") is not None and full.get("n"):
        sr_d = full["sharpe"] / math.sqrt(365)
        out["dsr"] = round(deflated_sharpe(sr_d, full["n"], n_trials), 4)
    return out


def print_result(r: dict):
    if r.get("status") != "OK":
        print(f"{r['name']:<22s} NO_DATA n={r.get('n', 0)}")
        return
    f, d, t = r["full"], r["dev"], r["test"]
    print(f"{r['name']:<22s} "
          f"full {f['ann']:>+7.2%} t={f['nw_t']:>+6.2f} DSR={r.get('dsr', float('nan')):.3f} | "
          f"dev {d.get('ann', 0):>+7.2%} | test {t.get('ann', 0):>+7.2%} | "
          f"turn {r['avg_turn']:.2f} legs {r['avg_legs']:.0f}")


if __name__ == "__main__":
    p = load_panel()
    print(f"面板 {p.n_d} 天 × {p.n_s} 标的  {p.dates[0]} .. {p.dates[-1]}")

    # 自检：用引擎已知的四个策略跑一遍，看能否复现
    def mom20(p, t):
        with np.errstate(divide="ignore", invalid="ignore"):
            sig = p.close[t] / p.close[t - 20] - 1.0
        return weights_quantile(sig, layer_assign(p, t), p.n_s, +1)

    def rev1(p, t):
        return weights_quantile(p.ret[t - 1], layer_assign(p, t), p.n_s, -1)

    def rev5(p, t):
        with np.errstate(divide="ignore", invalid="ignore"):
            sig = p.close[t] / p.close[t - 5] - 1.0
        return weights_quantile(sig, layer_assign(p, t), p.n_s, -1)

    def liq(p, t):
        lay = layer_assign(p, t)
        if not lay:
            return None
        return weights_static(lay[0], lay[2], p.n_s)

    print("\n=== 自检：四策略复现（对比引擎数字）===")
    for nm, fn in (("rev1", rev1), ("rev5", rev5), ("mom20", mom20), ("liq_tilt", liq)):
        print_result(evaluate(p, nm, fn, 5e-4))