"""波动率状态择时 probe：唯一未崩的方向，但未通过稳健性关卡。

## 发现路径

高收益扫描（high_return_scan.py）中，14 个配置有 1 个过门槛：
BTC 60 日趋势 + 波动率状态择时（只在 rng 处于过去 60 日 80 分位以上时持仓）。

## 等波动对照后的真信号

把杠杆缩到与买入持有相同的波动（46.8% 年化），剥离杠杆贡献：

| 配置 | 年化 | 波动 | MDD | 超额夏普 | CI 下界 | 逐年 |
|---|---:|---:|---:|---:|---:|---|
| 买入持有 | 23.8% | 46.8% | −53.0% | 0.42 | −21.6% | — |
| 纯 60 日趋势 | 11.8% | 46.8% | −56.5% | 0.17 | −31.0% | — |
| **波动状态择时** | **50.1%** | **46.8%** | **−28.1%** | **0.98** | **+6.6%** | 41/56/54% |

同样波动、同样成本，收益翻 4 倍、回撤砍半。不是杠杆能解释的。

rng 定义已核对（`build_panel.py:49`）：`rng[t] = (high[t]-low[t])/close[t]`，
t 日收盘时可知，用于 t+1 持仓 → PIT 合法。

## 但三道稳健性关卡全没过

1. **信号延后 1 日就崩**：+50.1% → −18.7%（夏普 0.98 → −0.49）
2. **换指标就崩**：用 close 计算的历史波动率代替 rng，+50.1% → −14.2%
3. **样本内大幅为负**：2020 −39.5%、2022 −53.9%，只有 2024 后稳定

分段验证倒是正的（前半 +45.6%、后半 +45.7%），
但结合上面三条，更像是 rng 当日值与次日收益的脆弱对齐，
或 2024 后特定市场状态，**不能当作稳健 edge 交付**。

## 结论

留档、继续观察，但不进候选、不接实盘。
这是今晚 14 个配置里唯一值得继续跟的，也是唯一在等波动口径下
明显优于买入持有的——但它的脆弱性同样是最高的。

**模拟盘下一步**：把信号改成「用 t-1 日 rng 判状态」重新扫描，
若能保持正收益才算真信号。这一关没过之前不推进。
"""
from __future__ import annotations

import numpy as np
from pathlib import Path

PANEL = Path(__file__).resolve().parents[2] / "_tmp" / "panel.npz"
OOS_START = "2024-01-01"
COST_SIDE = 0.0006
TARGET_VOL = 0.468          # 与买入持有对齐的年化波动


def ann(r: np.ndarray) -> float:
    return float(np.prod(1 + r) ** (365 / len(r)) - 1)


def mdd(r: np.ndarray) -> float:
    eq = np.cumprod(1 + r)
    return float((eq / np.maximum.accumulate(eq) - 1).min())


def pnl_from_pos(pos: np.ndarray, ret: np.ndarray) -> np.ndarray:
    pos = np.r_[0.0, pos[:-1]]
    turn = np.abs(np.diff(np.r_[0.0, pos]))
    return pos * ret - turn * COST_SIDE


def build_signals(ret: np.ndarray, rng: np.ndarray) -> dict[str, np.ndarray]:
    n = len(ret)
    mom = np.full(n, np.nan)
    for t in range(60, n):
        mom[t] = np.prod(1 + ret[t - 59:t + 1]) - 1
    trend = np.sign(np.nan_to_num(mom))

    vs = np.full(n, np.nan)
    for t in range(60, n):
        vs[t] = rng[t] > np.percentile(rng[t - 60:t], 80)

    vol_c = np.full(n, np.nan)
    for t in range(60, n):
        vol_c[t] = np.std(ret[t - 60:t])
    vs_c = np.full(n, np.nan)
    for t in range(60, n):
        vs_c[t] = vol_c[t] > np.percentile(vol_c[t - 60:t], 80)

    return {
        "trend": trend,
        "vs_rng": vs,
        "vs_rng_lag1": np.r_[np.nan, vs[:-1]],
        "vs_close": vs_c,
    }


def equal_vol(raw: np.ndarray, start: int) -> np.ndarray:
    k = (TARGET_VOL / np.sqrt(365)) / raw[start:].std()
    return raw * k


def main() -> None:
    d = np.load(PANEL, allow_pickle=True)
    syms = [str(x) for x in d["symbols"]]
    dates = [str(x) for x in d["dates"]][1:]
    btc = d["close"][:, syms.index("BTCUSDT")].astype(float)
    rng = d["rng"][1:, syms.index("BTCUSDT")].astype(float)
    ret = np.diff(btc) / btc[:-1]
    start = next(i for i, x in enumerate(dates) if x >= OOS_START)
    yrs = np.array([x[:4] for x in dates])
    sig = build_signals(ret, rng)

    print("=" * 88)
    print("波动率状态择时 probe（等波动口径，目标年化波动 46.8%）")
    print("=" * 88)

    configs = [
        ("买入持有", np.ones(len(ret))),
        ("纯60日趋势", sig["trend"]),
        ("趋势×高波(原始)", sig["trend"] * np.where(sig["vs_rng"] == 1, 2.0, 0.0)),
        ("趋势×高波(延后1日)", sig["trend"] * np.where(sig["vs_rng_lag1"] == 1, 2.0, 0.0)),
        ("趋势×close波动状态", sig["trend"] * np.where(sig["vs_close"] == 1, 2.0, 0.0)),
    ]
    for tag, pos in configs:
        raw = pnl_from_pos(np.nan_to_num(pos), ret)
        p = equal_vol(raw, start)[start:]
        yv = {y: ann(p[yrs[start:] == y]) for y in sorted(set(yrs[start:]))}
        print(f"\n  {tag}")
        print(f"    年化 {ann(p) * 100:+7.1f}%  波动 {p.std() * np.sqrt(365) * 100:5.1f}%  "
              f"MDD {mdd(p) * 100:6.1f}%  超额夏普 "
              f"{(ann(p) - 0.04) / (p.std() * np.sqrt(365)):5.2f}")
        print("    逐年 " + "  ".join(f"{y}:{v * 100:+.0f}%" for y, v in yv.items()))

    print("\n" + "=" * 88)
    print("判定：不进候选。延后1日 / 换指标 / 样本内 三关全崩。")
    print("      留档观察，待「t-1 日信号」版本验证后再推进。")
    print("=" * 88)


if __name__ == "__main__":
    main()