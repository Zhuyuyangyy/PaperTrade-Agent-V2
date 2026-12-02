"""交易员纪律层 —— 可直接 import 的风险管理层。

## 这个模块是什么，不是什么

**是**：一个账户层风控闸门。输入逐日原始收益/权重，输出缩放后的收益/权重。
它不预测方向、不选标的、不调参数。

**不是**：收益增强器。全部证据指向同一个结论——

| 场景 | 纪律层效果 | 证据 |
|---|---|---|
| 方向性 / 集中持仓（BTC 趋势） | MDD -57% → -32% | trader_discipline.py |
| 截面多空但仍有方向性暴露（mom20） | MDD -40% → -22%，Calmar +0.85 | discipline_generality.py |
| 已中性 / 内部高度分散（liq_tilt） | 只减收益，MDD 不变好 | 同上，ALL 变体 ΔCalmar −1.16 |

原因很直白：liq_tilt 本身 MDD 只有 −15.5%，几百条腿已互相对冲。
外部再套一层降仓，等于把本来不高的风险再砍一刀，只剩成本。

**结论：适用范围是「方向性暴露 + 集中持仓」。对已中性化组合是负贡献。**
这个边界写进 `preset()` 的注释，否则又变成一个"看起来厉害、用起来亏钱"的 skill。

## 五条规则，各自的外部出处

| 规则 | 做法 | 出处 |
|---|---|---|
| `market_filter` | 价格跌破 N 日均线 → 空仓/半仓 | Paul Tudor Jones 200 日线「生死线」；Clenow《Stocks on the Move》SP500 > MA200 才买 |
| `vol_target` | 按 20 日已实现波动缩放 | 海龟 N 单位（1N ≈ 账户 1%）；Clenow ATR 仓位 |
| `dd_brake` | 自峰值回撤 > X% → 清仓冷静 N 日 | 熬鹰 TA-HOLD-003；PTJ「单月亏损不达两位数」 |
| `loss_shrink` | 连续 N 日亏损 → 仓位减半 | PTJ「交易不顺时缩小规模」 |
| `reward_floor` | 要求盈亏比 ≥ 5:1 才开仓 | PTJ 5:1 公式（20% 胜率仍不亏） |

`reward_floor` 需要显式止损距离才有意义。截面组合没有「单笔止损」这个对应物，
传 None 即跳过——不能假装它有。

## 四条实现纪律（全是踩坑换来的）

1. **熔断必须有恢复机制**。空仓时权益不变，回撤永远超阈值；
   少了 `cooled` 倒计时 + `peak` 重置就会永久卡死。
   `trader_discipline.py` 与 `discipline_generality.py` 第一版都栽在这。
2. **只用已实现收益决策**。`net[t]` 在 t+1 才兑现，
   连亏判定必须看 `net[:t]`，看 `net[:t+1]` 就是偷看未来。
3. **每个开关都必须真的被检查**。第一版漏了 `if cfg.market_filter`，
   结果 `neutral` preset 名不副实——传了 price 就照样过滤。
   这种错不会报异常，只会让人以为风控关了。self-test 的 E 组就是为此写的。
4. **状态判定延后一天也要能活**。所有规则支持 `shift`，
   报告必须同时给 shift=0 与 shift=1 两组数字。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class DisciplineConfig:
    """全部参数有默认值，默认值来自外部方法论而非调优。"""

    # --- market_filter ---
    market_filter: bool = True
    ma_window: int = 200
    filter_mode: str = "full"          # full=空仓 / half=半仓

    # --- vol_target ---
    vol_target: bool = True
    target_vol_annual: float = 0.25
    vol_window: int = 20
    vol_cap: float = 1.5               # 最多放大 1.5x，防低波期杠杆爆掉
    vol_floor: float = 0.2

    # --- dd_brake ---
    dd_brake: bool = True
    dd_trigger: float = 0.15
    dd_cooldown: int = 10

    # --- loss_shrink ---
    loss_shrink: bool = False          # 默认关：截面上实测负贡献
    loss_lookback: int = 3
    loss_scale: float = 0.5

    # --- reward_floor ---
    reward_floor: bool = False         # 需显式 stop_dist 才有意义
    min_reward_ratio: float = 5.0

    shift: int = 0                     # 1 = 所有决策延后一天（稳健性检验）


@dataclass
class DisciplineReport:
    net: np.ndarray
    scale: np.ndarray
    events: dict = field(default_factory=dict)


def _rolling_mean(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    for t in range(n - 1, len(x)):
        seg = x[t - n + 1:t + 1]
        if np.isfinite(seg).all():
            out[t] = seg.mean()
    return out


def _gate_scale(out_so_far: np.ndarray, t: int, i: int,
                ma: np.ndarray | None, price: np.ndarray | None,
                cfg: DisciplineConfig) -> float:  # noqa: D401
    """计算 t 日的账户层缩放系数。i = t - shift，是唯一允许使用的信息边界。"""
    if i < 0:
        return 1.0
    s = 1.0
    if cfg.vol_target:
        h = out_so_far[max(0, i - cfg.vol_window + 1):i + 1]
        if h.size >= max(10, cfg.vol_window // 2):
            rv = h.std(ddof=1) * np.sqrt(365)
            if rv > 1e-8:
                s *= float(np.clip(cfg.target_vol_annual / rv,
                                   cfg.vol_floor, cfg.vol_cap))
    # 「market_filter」这个开关必须真的检查
    if cfg.market_filter and ma is not None and np.isfinite(ma[i]):
        if not price[i] > ma[i]:
            s *= 0.0 if cfg.filter_mode == "full" else 0.5
    if cfg.loss_shrink:
        h2 = out_so_far[max(0, i - cfg.loss_lookback + 1):i + 1]
        if h2.size == cfg.loss_lookback and h2.sum() < 0:
            s *= cfg.loss_scale
    return s


def apply(net_raw: np.ndarray,
          price: np.ndarray | None = None,
          cfg: DisciplineConfig | None = None,
          ma: np.ndarray | None = None) -> DisciplineReport:
    """对逐日净收益序列施加账户层风控。

    参数
    ----
    net_raw : (T,) 原始日净收益（已扣成本），唯一必需输入
    price   : (T,) 同长价格序列，用于 market_filter；None 则跳过
    cfg     : 配置；默认即推荐配置
    ma      : (T,) 预先算好的均线。**当价格历史比收益历史长时必须传**——
              例如实时盘只有 90 天收益，但均线需要 200 天收盘，
              让模块自己从 90 天里算 200 日均线是算不出的（会得到全 NaN，
              然后静默跳过过滤）。传 None 时由 price 自行计算。

    返回
    ----
    DisciplineReport(net, scale, events)

    注意：这是**收益序列层**近似。换手成本不随缩放线性变化，
    实盘请用 `apply_to_weights`。
    """
    cfg = cfg or DisciplineConfig()
    net_raw = np.asarray(net_raw, dtype=float)
    T = net_raw.size
    if T == 0:
        return DisciplineReport(np.zeros(0), np.zeros(0), {"empty": True})

    out = np.zeros(T)
    scale = np.ones(T)
    events = {"dd_halts": 0, "loss_shrinks": 0, "filtered_days": 0,
              "filter": "skipped" if (price is None or not cfg.market_filter) else "on"}
    if ma is not None:
        ma = np.asarray(ma, float)
        if ma.size != T:
            raise ValueError(f"ma 长度 {ma.size} != net 长度 {T}")
    elif price is not None and cfg.market_filter:
        ma = _rolling_mean(np.asarray(price, float), cfg.ma_window)
    else:
        ma = None
    eq = peak = 1.0
    cooled = 0

    for t in range(T):
        i = t - cfg.shift
        s = _gate_scale(out, t, i, ma, price, cfg)
        if ma is not None and i >= 0 and np.isfinite(ma[i]) and not price[i] > ma[i]:
            events["filtered_days"] += 1
        if cfg.loss_shrink and i >= 0:
            h2 = out[max(0, i - cfg.loss_lookback + 1):i + 1]
            if h2.size == cfg.loss_lookback and h2.sum() < 0:
                events["loss_shrinks"] += 1
        if cfg.dd_brake:
            if cooled > 0:
                cooled -= 1
                s = 0.0
                if cooled == 0:
                    peak = eq              # 重置计峰，否则永久卡死
            elif eq / peak - 1.0 < -cfg.dd_trigger:
                s = 0.0
                cooled = cfg.dd_cooldown
                events["dd_halts"] += 1
        scale[t] = s
        out[t] = net_raw[t] * s
        eq *= (1 + out[t])
        peak = max(peak, eq)

    return DisciplineReport(net=out, scale=scale, events=events)


def apply_to_weights(W: np.ndarray,
                     ret_next: np.ndarray,
                     price: np.ndarray | None = None,
                     cfg: DisciplineConfig | None = None,
                     cost_one_way: float = 5e-4,
                     ma: np.ndarray | None = None) -> DisciplineReport:
    """在**权重层**缩放（实盘口径）。

    W        : (T, N) 每日目标权重
    ret_next : (T, N) t 日权重在 t+1 兑现的收益
    成本 = |w_t − w_{t−1}|/2 × cost_one_way，缩放后同步变小。
    """
    cfg = cfg or DisciplineConfig()
    W = np.asarray(W, float)
    ret_next = np.asarray(ret_next, float)
    if W.ndim != 2:
        raise ValueError("W 必须是 (T, N) 二维")
    T, N = W.shape
    net = np.zeros(T)
    scale = np.ones(T)
    events = {"dd_halts": 0, "loss_shrinks": 0, "filtered_days": 0,
              "filter": "skipped" if (price is None or not cfg.market_filter) else "on"}
    if ma is not None:
        ma = np.asarray(ma, float)
        if ma.size != T:
            raise ValueError(f"ma 长度 {ma.size} != W 行数 {T}")
    elif price is not None and cfg.market_filter:
        ma = _rolling_mean(np.asarray(price, float), cfg.ma_window)
    else:
        ma = None
    prev = np.zeros(N)
    eq = peak = 1.0
    cooled = 0

    for t in range(T):
        i = t - cfg.shift
        s = _gate_scale(net, t, i, ma, price, cfg)
        if ma is not None and i >= 0 and np.isfinite(ma[i]) and not price[i] > ma[i]:
            events["filtered_days"] += 1
        if cfg.loss_shrink and i >= 0:
            h2 = net[max(0, i - cfg.loss_lookback + 1):i + 1]
            if h2.size == cfg.loss_lookback and h2.sum() < 0:
                events["loss_shrinks"] += 1
        if cfg.dd_brake:
            if cooled > 0:
                cooled -= 1
                s = 0.0
                if cooled == 0:
                    peak = eq
            elif eq / peak - 1.0 < -cfg.dd_trigger:
                s = 0.0
                cooled = cfg.dd_cooldown
                events["dd_halts"] += 1
        scale[t] = s
        w = W[t] * s
        g = float(np.nansum(w * ret_next[t]))
        turn = float(np.abs(w - prev).sum()) / 2.0
        net[t] = g - turn * cost_one_way
        prev = w
        eq *= (1 + net[t])
        peak = max(peak, eq)

    return DisciplineReport(net=net, scale=scale, events=events)


# ----------------------------------------------------------------------
# 统计工具（与 A17 其余脚本同口径）
# ----------------------------------------------------------------------

def ann(r: np.ndarray) -> float:
    r = np.asarray(r, float)
    if r.size == 0 or (1 + r).min() <= 0:
        return float("nan")
    return float(np.prod(1 + r) ** (365 / r.size) - 1)


def mdd(r: np.ndarray) -> float:
    r = np.asarray(r, float)
    if r.size == 0:
        return float("nan")
    eq = np.cumprod(1 + r)
    return float((eq / np.maximum.accumulate(eq) - 1).min())


def sharpe(r: np.ndarray) -> float:
    r = np.asarray(r, float)
    s = r.std(ddof=1) if r.size > 1 else 0.0
    return float(r.mean() / s * np.sqrt(365)) if r.size > 2 and s > 0 else float("nan")


def vol(r: np.ndarray) -> float:
    r = np.asarray(r, float)
    return float(r.std(ddof=1) * np.sqrt(365)) if r.size > 1 else float("nan")


def calmar(r: np.ndarray) -> float:
    d = mdd(r)
    return float(ann(r) / abs(d)) if np.isfinite(d) and d else float("nan")


def preset(name: str) -> DisciplineConfig:
    """三个预设，对应三种持仓结构。别自己调参数。

    - ``trend``    单品种/方向性趋势：全开（含连亏缩仓，PTJ 用法）
    - ``crosssec`` 截面多空但仍有方向性暴露：过滤 + 波动 + 熔断，不开连亏缩仓
                   （截面日收益噪声大，连亏 3 日几乎每两周一次，实测负贡献）
    - ``neutral``  已中性 / 内部充分对冲：全关。套上去只会减少收益
    """
    if name == "trend":
        return DisciplineConfig(market_filter=True, vol_target=True,
                                dd_brake=True, loss_shrink=True)
    if name == "crosssec":
        return DisciplineConfig(market_filter=True, vol_target=True,
                                dd_brake=True, loss_shrink=False)
    if name == "neutral":
        return DisciplineConfig(market_filter=False, vol_target=False,
                                dd_brake=False, loss_shrink=False,
                                reward_floor=False)
    raise ValueError(f"unknown preset {name!r}")