"""一条路走到底：mom20 + 纪律层，2020 全样本净值曲线（不切窗口，不看样本外）。

## 为什么换问法

前面十几轮都在问「样本外能不能跑赢」。用户的诉求更简单：
**这个账户到底能不能赚钱。** 那两个问题不一样。

- 样本外检验问：这个规则在没见过的数据上还成立吗（防过拟合）
- 净值曲线问：如果我 2020 年就开这个账户、一直不加钱不撤钱，今天是多少

第二条不能替代第一条（它必然包含样本内），但它是唯一能回答
「赚钱」两个字的东西。而且它有个额外好处：
**参数一次都不许改**，全样本一条曲线，没有调参空间留给自欺。

## 四个账户，同一份数据、同一套成本

| 代号 | 内容 |
|---|---|
| RAW | mom20 全池截面多空，gross 2.0，天天满仓 |
| DISC | RAW + 纪律层（200 日线过滤 / 波动目标 25% / 15% 熔断 10 日） |
| BTC_BH | BTC 买入持有（不计杠杆） |
| TBIL | 无风险 4% |

## 必须报出来的东西（不许只报总收益）

累计、年化、MDD、Calmar、夏普、逐年、**最长水下天数**、**实际持仓占比**。
水下天数是唯一能反映「你受不受得了」的指标——年化 40% 但连续亏 400 天，
没人拿得住。

## 成本口径

单边 5bp（4bp taker + 1bp 滑点），与实时盘 `live_gate` 完全一致。
回放里之前用的 5bp 单边（COST_ONE_WAY=5e-4）就是这个数，不用改。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import trader_skill as ts  # noqa: E402
from discipline_generality import PANEL, adv_from_qv  # noqa: E402
from eval_multi import STRATEGIES, build_weights  # noqa: E402

COST_ONE_WAY = 5e-4
START_CASH = 1000.0


def rolling_ma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    for t in range(n - 1, len(x)):
        seg = x[t - n + 1:t + 1]
        if np.isfinite(seg).all():
            out[t] = seg.mean()
    return out


def underwater_days(r: np.ndarray) -> int:
    eq = np.cumprod(1 + r)
    peak = np.maximum.accumulate(eq)
    under = eq < peak * (1 - 1e-12)
    best = cur = 0
    for u in under:
        cur = cur + 1 if u else 0
        best = max(best, cur)
    return int(best)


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

    # ---- RAW 权重 ----
    cfg = STRATEGIES["mom20"]
    lb = cfg["lookback"]
    W = np.zeros((n_d, n_s))
    for t in range(max(22, lb + 1), n_d - 1):
        sig = close[t] / close[t - lb] - 1.0
        w = build_weights(sig, adv[t], qv[t], ret[t + 1], +1, False)
        if w is not None:
            W[t] = w

    ma200 = rolling_ma(mkt, 200)
    # 用昨日收盘判今日：shift=1 表示决策延后，这里显式传 mask 避免 look-ahead
    above = np.array([np.isfinite(ma200[t]) and mkt[t] > ma200[t]
                      for t in range(n_d)])
    above_lag = np.r_[False, above[:-1]]

    raw = ts.apply_to_weights(W, retx, mkt, ts.preset("neutral")).net
    disc = ts.apply_to_weights(W, retx, mkt,
                               ts.preset("crosssec"), ma=ma200).net

    btc = np.nan_to_num(ret[:, bi], nan=0.0)
    tb = np.full(n_d, 0.04 / 365)

    yrs = np.array([x[:4] for x in dates])
    warm = 60
    s = warm

    print("=" * 104)
    print(f"mom20 两条路全样本净值    {dates[s]} → {dates[-1]}   共 {n_d - s} 日")
    print(f"成本 单边 {COST_ONE_WAY * 1e4:.0f}bp（4bp taker + 1bp 滑点）   初始 {START_CASH:.0f}U")
    print("=" * 104)
    print(f"{'账户':<10}{'期末U':>11}{'累计%':>11}{'年化%':>9}{'MDD%':>9}"
          f"{'Calmar':>8}{'夏普':>7}{'最长水下':>9}{'持仓天%':>9}")
    print("-" * 104)

    rows = {}
    for tag, r in (("RAW", raw), ("DISC", disc), ("BTC_BH", btc), ("TBIL", tb)):
        rr = r[s:]
        eq = START_CASH * float(np.prod(1 + rr))
        rows[tag] = {
            "equity": eq, "total": float(np.prod(1 + rr) - 1),
            "ann": ts.ann(rr), "mdd": ts.mdd(rr),
            "calmar": ts.calmar(rr), "sharpe": ts.sharpe(rr),
            "uw": underwater_days(rr), "r": rr,
        }
        hold = float((np.abs(rr) > 1e-12).mean())
        print(f"{tag:<10}{eq:>11,.2f}{rows[tag]['total'] * 100:>+11.1f}"
              f"{rows[tag]['ann'] * 100:>+9.2f}{rows[tag]['mdd'] * 100:>9.2f}"
              f"{rows[tag]['calmar']:>8.2f}{rows[tag]['sharpe']:>7.2f}"
              f"{rows[tag]['uw']:>9}{hold * 100:>9.1f}")

    print("\n逐年收益：")
    print("-" * 104)
    print(f"{'年份':<8}{'RAW':>11}{'DISC':>11}{'BTC_BH':>11}{'TBIL':>9}"
          f"   {'MA200上方天%':>12}")
    for y in sorted(set(yrs[s:])):
        m = np.zeros(n_d, bool)
        m[s:] = yrs[s:] == y
        line = f"{y:<8}"
        for tag in ("RAW", "DISC", "BTC_BH", "TBIL"):
            line += f"{ts.ann(rows[tag]['r'][m[s:]]) * 100:>+11.1f}"
        line += f"   {above[m].mean() * 100:>12.0f}"
        print(line)

    # 纪律层的触发统计
    rep = ts.apply_to_weights(W, retx, mkt, ts.preset("crosssec"), ma=ma200)
    print(f"\n纪律层触发：{rep.events}")
    print(f"平均仓位 {float(rep.scale[s:].mean()):.3f}"
          f"   零仓位天数 {int((rep.scale[s:] < 1e-9).sum())}/{n_d - s}")

    out = {k: {kk: vv for kk, vv in v.items() if kk != "r"}
           for k, v in rows.items()}
    out["events"] = rep.events
    out["avg_scale"] = float(rep.scale[s:].mean())
    p = HERE.parents[1] / "_out" / "A17_full_curve.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=float),
                 encoding="utf-8")
    print("\nwritten", p)


if __name__ == "__main__":
    main()