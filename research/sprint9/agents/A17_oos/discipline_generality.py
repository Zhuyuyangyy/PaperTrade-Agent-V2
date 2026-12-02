"""纪律层通用性检验：把熬鹰那套风控套到 A17 的四个截面策略上。

## 问题

`trader_discipline.py` 在 BTC 单品种趋势上把 MDD 从 -57% 压到 -32%，
但那只证明它对这个策略有效。要对得起「可复用 skill」这个说法，
必须证明它**换一个信号、换一个持仓结构**仍然有效。

A17 的四个截面策略是最硬的对照组：
- 信号完全不同（反转 / 动量 / 纯流动性倾斜）
- 持仓结构完全不同（几百条腿多空，不是单品种满仓）
- 收益量级完全不同（日频几十 bp，不是年化几十 %）

如果纪律层只在单品种趋势上管用，它就是特例，不该被蒸馏成 skill。

## 纪律层怎么移植到组合层

单品种那套（ADX 状态机 / ATR 止损 / 方向冷却）绑死在「一个仓位」上，
搬到几百条腿的组合里没有对应物。能迁移的是**账户层**的四条：

| 代号 | 规则 | 外部来源 |
|---|---|---|
| REG | 大盘跌破 200 日均线 → 全部空仓 | PTJ / Clenow 市场过滤器 |
| VOL | 按 20 日已实现波动缩放，目标年化 25% | 海龟 N 单位、波动率目标 |
| DD  | 账户自峰值回撤 > 15% → 清仓冷静 10 日 | 熬鹰 TA-HOLD-003 |
| AM  | 连续 3 日亏损 → 仓位减半（反马丁格尔） | PTJ「亏损时缩小规模」 |

## 关键设计：先算一次权重，再跑六种叠加

如果把纪律层直接写进信号循环，每个变体都会重新算一遍权重，
既慢又容易因为浮点差异让两个变体不可比。这里先把四个策略的
**原始权重矩阵**算出来缓存（float32），再在权重上做缩放：

    w'[t] = scale_t * w[t]

这样六个变体用的是**逐字节相同**的选股结果，差别只来自账户层。
`scale_t` 只用 t 及之前的信息（regime 用 t 日收盘，vol/DD/AM 用已实现收益），
t 日的仓位在 (t, t+1] 上兑现——与 A17 全部脚本同一口径。

## 判定

不比绝对收益（缩放天然改变收益），比三件东西：
1. **MDD 是否被压下来**（这是纪律层唯一的硬承诺）
2. **Calmar 是否提高**（收益/回撤，缩放不改这个比值的方向）
3. **风险调整后是否仍为正**（夏普，防「靠缩仓把收益缩没了」）

再加一条 t-1 检验：把 scale_t 整体延后一天，看结论是否翻转。
熬鹰 BTC 上 t-1 后年化腰斩但 MDD 几乎不变——回撤控制是真的，收益数字是脆的。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from eval_multi import (COST_ONE_WAY, MIN_QV, STRATEGIES,  # noqa: E402
                        build_weights)

PANEL = HERE.parents[1] / "_tmp" / "panel.npz"
OUT = HERE.parents[1] / "_out"
OOS_START = "2024-01-01"
TARGET_VOL = 0.25          # 组合层目标年化波动
DD_TRIGGER = 0.15
DD_COOLDOWN = 10
AM_LOOKBACK = 3
AM_SCALE = 0.5
VOL_CAP = 1.5
VOL_FLOOR = 0.2


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------

def ann(r: np.ndarray) -> float:
    if r.size == 0 or (1 + r).min() <= 0:
        return float("nan")
    return float(np.prod(1 + r) ** (365 / r.size) - 1)


def mdd(r: np.ndarray) -> float:
    if r.size == 0:
        return float("nan")
    eq = np.cumprod(1 + r)
    return float((eq / np.maximum.accumulate(eq) - 1).min())


def sharpe(r: np.ndarray) -> float:
    s = r.std(ddof=1)
    return float(r.mean() / s * np.sqrt(365)) if r.size > 2 and s > 0 else float("nan")


def vol(r: np.ndarray) -> float:
    return float(r.std(ddof=1) * np.sqrt(365)) if r.size > 2 else float("nan")


def calmar(r: np.ndarray) -> float:
    d = mdd(r)
    return float(ann(r) / abs(d)) if np.isfinite(d) and d != 0 else float("nan")


def load_panel():
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    close = d["close"].astype(float)
    qv = d["qv"].astype(float)
    # NaN/0 价格一律视为缺失，避免 inf 污染排序
    close = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    return dates, syms, close, qv


def adv_from_qv(qv: np.ndarray, n_d: int) -> np.ndarray:
    """20 日对数成交额均值，与 eval_multi.run 同口径。"""
    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(qv, np.nan, dtype=float)
    for t in range(20, n_d):
        adv[t] = np.nanmean(logq[t - 20:t], axis=0)
    return adv


# --------------------------------------------------------------------------
# 原始权重矩阵（与 eval_multi.run 逐字节同口径）
# --------------------------------------------------------------------------

def build_wmatrix(cfg: dict, close, qv, adv, ret) -> np.ndarray:
    n_d, n_s = close.shape
    lb, sign, static = cfg["lookback"], cfg["sign"], cfg.get("static", False)
    W = np.zeros((n_d, n_s), dtype=np.float32)
    for t in range(max(22, lb + 1), n_d - 1):
        if static:
            sig = None
        elif lb == 1:
            sig = ret[t - 1]
        else:
            with np.errstate(divide="ignore", invalid="ignore"):
                sig = close[t] / close[t - lb] - 1.0
        w = build_weights(sig, adv[t], qv[t], ret[t + 1],
                          +1 if sign > 0 else -1, static)
        if w is None:
            continue
        W[t] = w.astype(np.float32)
    return W


# --------------------------------------------------------------------------
# 账户层叠加
# --------------------------------------------------------------------------

VARIANTS = {
    "RAW":  {},
    "REG":  {"regime": True},
    "VOL":  {"vol": True},
    "DD":   {"dd": True},
    "AM":   {"am": True},
    "ALL":  {"regime": True, "vol": True, "dd": True, "am": True},
    "ALL_SOFT": {"regime": "soft", "vol": True, "dd": True, "am": True},
}


def apply_overlay(W: np.ndarray, retx: np.ndarray, mkt: np.ndarray,
                  ma200: np.ndarray, flags: dict, shift: int = 0) -> dict:
    """在权重矩阵上叠加账户层缩放。

    retx[t] = ret[t+1]，即 t 日建仓在下一个交易日的收益。
    shift=1 表示把 scale 决策延后一天（t-1 检验）。
    """
    n_d = W.shape[0]
    scales = np.ones(n_d)
    net = np.zeros(n_d)
    prev = np.zeros(W.shape[1])
    eq = peak = 1.0
    cooled = 0
    halts = 0
    for t in range(n_d):
        s = 1.0
        i = t - shift                      # 决策只用 i 及之前
        if i >= 0:
            if flags.get("vol"):
                h = net[max(0, i - 20):i]
                if h.size >= 10:
                    rv = h.std(ddof=1) * np.sqrt(365)
                    if rv > 0:
                        s *= float(np.clip(TARGET_VOL / rv, VOL_FLOOR, VOL_CAP))
            if flags.get("regime"):
                below = not (np.isfinite(ma200[i]) and mkt[i] > ma200[i])
                if below:
                    s *= 0.0 if flags["regime"] is True else 0.5
            if flags.get("am"):
                # 必须只用已实现收益：net[i] 在 i+1 日才兑现，决策时刻不可见
                h = net[max(0, i - AM_LOOKBACK):i]
                if h.size == AM_LOOKBACK and h.sum() < 0:
                    s *= AM_SCALE
            if flags.get("dd"):
                # 冷静期倒计时优先；结束后重置计峰，否则空仓时权益不动、
                # 回撤永远 > 阈值，会每轮重新触发、永不恢复
                # （trader_discipline.py 踩过同一个坑）
                if cooled > 0:
                    cooled -= 1
                    s = 0.0
                    if cooled == 0:
                        peak = eq
                elif eq / peak - 1.0 < -DD_TRIGGER:
                    s = 0.0
                    cooled = DD_COOLDOWN
                    halts += 1
        scales[t] = s
        w = W[t].astype(float) * s
        g = float(np.nansum(w * retx[t]))
        turn = float(np.abs(w - prev).sum()) / 2.0
        r = g - turn * COST_ONE_WAY
        net[t] = r
        prev = w
        eq *= (1 + r)
        peak = max(peak, eq)
    return {"net": net, "scale": scales, "halts": halts}


def report(tag: str, r: np.ndarray, yrs: np.ndarray) -> dict:
    a, d, s, v = ann(r), mdd(r), sharpe(r), vol(r)
    c = a / abs(d) if np.isfinite(d) and d else float("nan")
    yearly = {y: ann(r[yrs == y]) for y in sorted(set(yrs))}
    return {"tag": tag, "ann": a, "mdd": d, "calmar": c, "sharpe": s,
            "vol": v, "yearly": yearly}


def main() -> None:
    dates, syms, close, qv = load_panel()
    n_d, n_s = close.shape
    bi = syms.index("BTCUSDT")
    mkt = close[:, bi]
    ma200 = np.full(n_d, np.nan)
    for t in range(200, n_d):
        seg = mkt[t - 199:t + 1]
        if np.isfinite(seg).all():
            ma200[t] = seg.mean()

    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    retx = np.full_like(ret, 0.0)
    retx[:-1] = np.nan_to_num(ret[1:], nan=0.0)   # 未知/缺失收益记 0

    logq = np.log(np.maximum(qv, 1.0))
    adv = adv_from_qv(qv, n_d)

    ds = dates
    oos = np.array([d >= OOS_START for d in ds])
    yrs = np.array([d[:4] for d in ds])
    start = int(np.argmax(oos))

    print("=" * 108)
    print(f"纪律层通用性检验   样本外 {ds[start]} → {ds[-1]}  共 {int(oos.sum())} 日"
          f"   目标波动 {TARGET_VOL * 100:.0f}%   回撤熔断 {DD_TRIGGER * 100:.0f}%")
    print(f"市场过滤器：BTC 收盘 vs 200 日均线（跌破 → 空仓/半仓）")
    print("=" * 108)

    allres = {}
    for name, cfg in STRATEGIES.items():
        print(f"\n▸ {name}  {cfg['desc']}", flush=True)
        W = build_wmatrix(cfg, close, qv, adv, ret)
        print(f"  有效建仓日 {int((np.abs(W).sum(1) > 0).sum())} / {n_d}", flush=True)
        blocks = {}
        print(f"  {'变体':<10}{'年化%':>9}{'MDD%':>9}{'Calmar':>9}{'夏普':>8}"
              f"{'波动%':>8}{'平均仓位':>10}  逐年")
        print("  " + "-" * 100)
        for vtag, flags in VARIANTS.items():
            rr = apply_overlay(W, retx, mkt, ma200, flags)
            net = rr["net"]
            o = net[start:]
            st = report(vtag, o, yrs[start:])
            avg_s = float(np.mean(rr["scale"][start:]))
            blocks[vtag] = {**st, "avg_scale": avg_s}
            yr = " ".join(f"{y}:{v * 100:+.0f}" for y, v in st["yearly"].items())
            print(f"  {vtag:<10}{st['ann'] * 100:>+9.2f}{st['mdd'] * 100:>9.2f}"
                  f"{st['calmar']:>9.2f}{st['sharpe']:>8.2f}{st['vol'] * 100:>8.1f}"
                  f"{avg_s:>10.2f}  {yr}")
        # t-1 检验
        rr = apply_overlay(W, retx, mkt, ma200, VARIANTS["ALL"], shift=1)
        st = report("ALL_t-1", rr["net"][start:], yrs[start:])
        blocks["ALL_t-1"] = st
        print(f"  {'ALL_t-1':<10}{st['ann'] * 100:>+9.2f}{st['mdd'] * 100:>9.2f}"
              f"{st['calmar']:>9.2f}{st['sharpe']:>8.2f}{st['vol'] * 100:>8.1f}"
              f"{'':>10}  " + " ".join(f"{y}:{v * 100:+.0f}" for y, v in st["yearly"].items()))
        allres[name] = blocks

    # ------------------------------------------------------------------
    print("\n" + "=" * 108)
    print("汇总：纪律层是否压住回撤 / 提高 Calmar")
    print("=" * 108)
    print(f"{'策略':<10}{'组件':<10}{'ΔMDD(pp)':>11}{'ΔCalmar':>10}{'Δ夏普':>9}  结论")
    print("-" * 108)
    verdict = {}
    for name, blocks in allres.items():
        base = blocks["RAW"]
        for vtag in ("REG", "VOL", "DD", "AM", "ALL", "ALL_SOFT", "ALL_t-1"):
            cur = blocks[vtag]
            dm = (cur["mdd"] - base["mdd"]) * 100
            dc = cur["calmar"] - base["calmar"]
            dsh = cur["sharpe"] - base["sharpe"]
            good = (dm > 1.0) and (dc > 0)
            verdict[(name, vtag)] = bool(good)
            print(f"{name:<10}{vtag:<10}{dm:>+11.2f}{dc:>+10.2f}{dsh:>+9.2f}"
                  f"  {'改善' if good else ('—' if abs(dm) < 1 else '变差')}")
        print()

    n_ok = sum(verdict.values())
    n_tot = len(verdict)
    print(f"改善组合 {n_ok}/{n_tot}。"
          f"ALL/SOFT 在四个策略上的通过数 "
          f"{sum(verdict[(n, v)] for n in allres for v in ('ALL', 'ALL_SOFT'))}/8")

    OUT.mkdir(exist_ok=True)
    p = OUT / "A17_discipline_generality.json"
    p.write_text(json.dumps(allres, ensure_ascii=False, indent=1, default=float),
                 encoding="utf-8")
    print("written", p)


if __name__ == "__main__":
    main()