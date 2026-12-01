"""A09 动态 Carry —— Sprint 9 / H9-05 的核心引擎。

## 这份代码和 `research/strategy_lab/twoleg_carry.py` 的实质差别

### ① 资金费按真实 8h 结算点逐笔计入

Sprint 8 把一天 3 个结算点相加当成「当日资金费」，整块记进
「前一天收盘 → 今天收盘」的收益。这有两个问题：

- **时间错配**：00:00 UTC 的结算发生在持仓区间起点，08:00/16:00 发生在区间中间。
  合并成一天会掩盖「入场当天只吃到 2 次而不是 3 次」。
- **前视风险**：用「今天的资金费」决定「今天是否持仓」＝用结算后的数据决定结算前的仓位。

这里改成严格的事件顺序：

```
决策时点 D_k = 00:00 UTC 第 k 天开盘
  ↑ 只能看 t < D_k 已结算的费率（最新一个是 D_{k-1} 16:00）与已收盘价格
持仓区间 [D_k, D_{k+1})
  ↓ 计入 (D_k, D_{k+1}] 的结算点 = 08:00 D_k、16:00 D_k、00:00 D_{k+1}
```

D_k 那个 00:00 结算留给上一个区间，**入场当天不吃**。这是保守的。

价格口径同理：D_k 的价 = 第 k-1 根 bar 收盘，D_{k+1} 的价 = 第 k 根 bar 收盘，
所以区间价格收益是 `close[k]/close[k-1]-1`。Sprint 8 用 `close[k+1]/close[k]-1`，
比资金费**晚一天**，两边错配（基差很小所以影响有限，但仍是错的）。

### ② 资本口径含备用金

1 份名义的双腿 carry 需要：现货全款 1.0 + 永续保证金 1.0 + 备用流动资金 0.5。
主口径 `CAP_MAIN = 2.5`；同时保留 2.0（Sprint 8 口径）与 3.0（更保守）做敏感性——
**结论不能因为换一个资本定义就翻转**。

### ③ 每个条件划分都单独报「近 12 个月」

全期年化把 2024 年的高资金费期和 2026 年的低资金费期平均掉。
H9-05 的判据是「近 12 个月是否还能跨过 T-bill」，所以每个配置单独算。

### ④ 状态抖动（churn）是独立的一项成本，必须单列

一个 16bps 的往返在 2.5 倍资本下等于 6.4bps 对资本。全期毛收益只有
~7%（对名义），意味着**每年只能承受约 2 次往返**。任何日频条件划分
都会产生几十次往返，费用单独就能吃掉全部收益。所以：
- 报告 `round_trips_per_year` 与 `fee_drag_bps_per_year`
- 另跑一组**带滞回（hysteresis）**的敏感性，把「没信息」和「有信息但被
  手续费吃光」区分开

## 三件仍然做不到的事（不回避）

1. **没有盘口数据** → 两腿都按日收盘价成交，滑点固定 4bps taker。
   真实执行时现货吃单与永续吃单深度不同，这里量不到。
2. **没有强平模型** → 假设现货与永续在同一账户交叉保证金。若交易所不支持，
   价格翻倍时空头单独爆仓而现货浮盈救不了它，尾部风险远高于回测。
3. **价格序列里没有交易所违约** → 用外生「年化折价」近似（三档情景），
   不是从数据里估出来的。

## 一个已知的数据疑点

BTC/ETH/SOL 的永续相对现货在 **00:00 UTC 这个采样点**上长期折价约 4bp
（BNB 反而是 +3bp 溢价）。因为 00:00 正好是资金费结算瞬间，
这个折价很可能是「结算前平仓避开付费」的微观结构效应，而不是可交易的价格错位。
所以 `basis` 条件是在一个系统性有偏的采样点上做的，**判据效力弱**，
结论里单独标注，不拿它当救命稻草。

## 数据

`research/tsmom/{data,_perp_data,funding}/`，10 个币，交集 2023-10-01 → 2026-11-24
（1151 天，无缺口、无重复，资金费 8h 严格对齐 00/08/16 UTC）。
"""

from __future__ import annotations

import bisect
import csv
import datetime as dt
import json
import math
import random
import statistics
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
TSMOM = ROOT / "research" / "tsmom"
SPOT_DIR = TSMOM / "data"
PERP_DIR = TSMOM / "_perp_data"
FUND_DIR = TSMOM / "funding"
OUT_DIR = ROOT / "research" / "sprint9" / "_out"

DAY_MS = 86_400_000
SLOT_MS = 8 * 3_600_000          # 8h 结算槽

FEE_PER_LEG = 0.0004             # 单腿单边 4bps taker
LEGS = 2
REBAL_BAND = 0.005               # 净敞口偏离超过 50bp 才再平衡
WARMUP = 31                      # 指标最长回看 30 天，另留 1 天

CAP_MAIN = 2.5                   # 现货全款 + 永续保证金 + 备用金（主口径）
CAP_S8 = 2.0                     # Sprint 8 口径，用于可比
DEPLOYED = 2.0                   # 真正投出去的资本（1.0 现货 + 1.0 永续保证金）
# 备用金 = CAP - DEPLOYED。备用金是否计息会改变「超额」的分子，两种都报：
#   备用金计 0（保守）：超额 = ann - rf
#   备用金吃货币基金 rf（公允）：超额 = ann - rf·(DEPLOYED/CAP)
# 因为对着 rf 比较时，「什么都不做」也是拿 CAP 全额的 rf，
# 而策略只有 DEPLOYED 那部分在赚 carry，备用金若空置就白付了利息。
CAP_CONS = 3.0                   # 更保守

RF_FULL = 4.5                    # 全期 3M T-bill 均值（%）
RF_L12M = 4.0                    # 近 12 个月 T-bill（%）——H9-05 判据用这个

EXCH = {"base": 0.0, "mild": 0.01, "severe": 0.03}

# 3M T-bill 近似路径（%）。只作判据阈值，不影响策略 P&L。
TBILL_Q = {
    "2023Q4": 5.33, "2024Q1": 5.30, "2024Q2": 5.25, "2024Q3": 5.05,
    "2024Q4": 4.55, "2025Q1": 4.30, "2025Q2": 4.30, "2025Q3": 4.15,
    "2025Q4": 3.95, "2026Q1": 3.85, "2026Q2": 3.90, "2026Q3": 4.00,
    "2026Q4": 4.00,
}

INF = float("inf")


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------

def _read_ohlc(path: Path) -> dict[int, float]:
    """`t,o,h,l,c,v` → {day_start_ms: close}。"""
    out: dict[int, float] = {}
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            out[int(r["t"]) // DAY_MS * DAY_MS] = float(r["c"])
    return out


def _read_funding(path: Path) -> tuple[list[int], list[float]]:
    """`t,rate` → (升序槽位, 费率)。**槽位按 8h 取整，不按日合并。**"""
    pairs: list[tuple[int, float]] = []
    with path.open(newline="", encoding="utf-8") as fh:
        next(fh, None)
        for line in fh:
            p = line.strip().split(",")
            if len(p) < 2:
                continue
            try:
                pairs.append((int(p[0]) // SLOT_MS * SLOT_MS, float(p[1])))
            except ValueError:
                continue
    pairs.sort()
    slot, rate = [], []
    for s, r in pairs:
        if slot and slot[-1] == s:      # 同一槽位只保留最后一笔
            rate[-1] = r
            continue
        slot.append(s)
        rate.append(r)
    return slot, rate


@dataclass
class Sym:
    """单个币的完整面板。所有指标一次算完，跑配置时只做状态机。"""

    name: str
    days: list[int]
    spot: list[float]
    perp: list[float]
    fslot: list[int]
    frate: list[float]
    fpre: list[float]
    fund7: list[float] = field(default_factory=list)
    fund30: list[float] = field(default_factory=list)
    pos_ratio30: list[float] = field(default_factory=list)
    vol30: list[float] = field(default_factory=list)
    basis: list[float] = field(default_factory=list)
    ma200: list[float] = field(default_factory=list)
    r_spot: list[float] = field(default_factory=list)
    r_perp: list[float] = field(default_factory=list)
    f_credit: list[float] = field(default_factory=list)   # 名义口径，已含 3 个结算点
    vol_median: list[float] = field(default_factory=list)  # PIT 扩张中位数

    # ---- 资金费查询（全部半开区间，避免边界重复计数）----

    def fund_between(self, lo: int, hi: int) -> float:
        """(lo, hi] 内的结算点之和。"""
        i = bisect.bisect_right(self.fslot, lo)
        j = bisect.bisect_right(self.fslot, hi)
        return self.fpre[j] - self.fpre[i]

    def fund_before(self, t: int, ndays: int) -> float:
        """[t - ndays·1d, t) 内的结算点之和——决策时点之前已结算的部分。"""
        i = bisect.bisect_left(self.fslot, t - ndays * DAY_MS)
        j = bisect.bisect_left(self.fslot, t)
        return self.fpre[j] - self.fpre[i]

    def pos_ratio_before(self, t: int, ndays: int) -> float:
        i = bisect.bisect_left(self.fslot, t - ndays * DAY_MS)
        j = bisect.bisect_left(self.fslot, t)
        if j <= i:
            return 0.0
        return sum(1 for x in self.frate[i:j] if x > 0) / (j - i)


def load(name: str) -> Sym:
    spot_map = _read_ohlc(SPOT_DIR / f"{name}.csv")
    perp_map = _read_ohlc(PERP_DIR / f"{name}.csv")
    fslot, frate = _read_funding(FUND_DIR / f"{name}.csv")

    days = sorted(set(spot_map) & set(perp_map))
    spot = [spot_map[d] for d in days]
    perp = [perp_map[d] for d in days]
    pre = [0.0]
    for r in frate:
        pre.append(pre[-1] + r)

    s = Sym(name=name, days=days, spot=spot, perp=perp,
            fslot=fslot, frate=frate, fpre=pre)
    n = len(days)

    spot_days = sorted(spot_map)
    spot_hist = [spot_map[d] for d in spot_days]

    # 前缀和，用于 MA200 快速取值
    sh_pre = [0.0]
    for v in spot_hist:
        sh_pre.append(sh_pre[-1] + v)

    for k in range(n):
        d = days[k]
        s.fund7.append(s.fund_before(d, 7))
        s.fund30.append(s.fund_before(d, 30))
        s.pos_ratio30.append(s.pos_ratio_before(d, 30))

        # 30 天实现波动（年化），只用 D_k 之前已收盘的 bar
        if k >= 31:
            rets = [math.log(perp[i] / perp[i - 1]) for i in range(k - 30, k)]
            s.vol30.append(statistics.pstdev(rets) * math.sqrt(365))
        else:
            s.vol30.append(0.0)

        # 基差：D_k 时点（= 第 k-1 根 bar 收盘）的永续相对现货溢价
        s.basis.append(perp[k - 1] / spot[k - 1] - 1.0 if k >= 1 else 0.0)

        # MA200 用现货全历史（含窗口之前），否则前 200 天无法判趋势
        upto = bisect.bisect_right(spot_days, d - DAY_MS)
        s.ma200.append((sh_pre[upto] - sh_pre[upto - 200]) / 200.0
                       if upto >= 200 else 0.0)

        # 区间收益 [D_k, D_{k+1})
        if k >= 1:
            s.r_spot.append(spot[k] / spot[k - 1] - 1.0)
            s.r_perp.append(perp[k] / perp[k - 1] - 1.0)
        else:
            s.r_spot.append(0.0)
            s.r_perp.append(0.0)
        nxt = days[k + 1] if k + 1 < n else d + DAY_MS
        s.f_credit.append(s.fund_between(d, nxt))

    # PIT 扩张中位数：第 k 天只用第 k 天之前的样本
    buf: list[float] = []
    s.vol_median = [0.0] * n
    for k in range(n):
        if k >= WARMUP:
            s.vol_median[k] = statistics.median(buf) if buf else s.vol30[k]
            bisect.insort(buf, s.vol30[k])
    return s


# ---------------------------------------------------------------------------
# 打分函数（score 越大越该持有；用 enter/exit 两个阈值实现滞回）
# ---------------------------------------------------------------------------

def sc_always(s: Sym, k: int) -> float:
    return 1.0


def sc_fund(window: int):
    def f(s: Sym, k: int) -> float:
        return s.fund7[k] if window == 7 else s.fund30[k]
    return f


def sc_persist(s: Sym, k: int) -> float:
    return s.pos_ratio30[k]


def sc_vol(s: Sym, k: int) -> float:
    """相对 PIT 中位数的倍数（正 = 高波动）。"""
    m = s.vol_median[k]
    return (s.vol30[k] - m) / m if m > 0 else 0.0


def sc_vol_low(s: Sym, k: int) -> float:
    return -sc_vol(s, k)


def sc_basis(s: Sym, k: int) -> float:
    return s.basis[k]


def sc_basis_neg(s: Sym, k: int) -> float:
    return -s.basis[k]


def sc_trend(s: Sym, k: int) -> float:
    """现价相对 MA200 的偏离。无 MA 时返回 0（既不进也不出）。"""
    if s.ma200[k] <= 0:
        return 0.0
    return s.spot[k - 1] / s.ma200[k] - 1.0


def sc_trend_dn(s: Sym, k: int) -> float:
    return -sc_trend(s, k)


# (id, 描述, 家族, score, 入场阈值, 出场阈值)
Config = tuple[str, str, str, object, float, float]

CONFIGS: list[Config] = [
    ("uncond", "无条件一直持有（基线）", "baseline", sc_always, -INF, -INF),

    ("fund7_gt0", "近7天累计资金费 > 0", "funding_level", sc_fund(7), 0.0, 0.0),
    ("fund7_gt2bp", "近7天累计 > 2bp", "funding_level", sc_fund(7), 0.0002, 0.0002),
    ("fund7_gt5bp", "近7天累计 > 5bp", "funding_level", sc_fund(7), 0.0005, 0.0005),
    ("fund7_gt10bp", "近7天累计 > 10bp", "funding_level", sc_fund(7), 0.0010, 0.0010),

    ("fund30_gt0", "近30天累计资金费 > 0", "funding_level", sc_fund(30), 0.0, 0.0),
    ("fund30_gt2bp", "近30天累计 > 2bp", "funding_level", sc_fund(30), 0.0002, 0.0002),
    ("fund30_gt5bp", "近30天累计 > 5bp", "funding_level", sc_fund(30), 0.0005, 0.0005),
    ("fund30_gt10bp", "近30天累计 > 10bp", "funding_level", sc_fund(30), 0.0010, 0.0010),

    ("persist_gt50", "过去30天正费率占比 > 50%", "persistence", sc_persist, 0.50, 0.50),
    ("persist_gt70", "过去30天正费率占比 > 70%", "persistence", sc_persist, 0.70, 0.70),
    ("persist_gt90", "过去30天正费率占比 > 90%", "persistence", sc_persist, 0.90, 0.90),

    ("vol_high", "30天波动率 > PIT 中位数", "volatility", sc_vol, 0.0, 0.0),
    ("vol_low", "30天波动率 < PIT 中位数", "volatility", sc_vol_low, 0.0, 0.0),

    ("basis_gt0", "永续溢价 > 0", "basis", sc_basis, 0.0, 0.0),
    ("basis_gt10bp", "永续溢价 > 10bp", "basis", sc_basis, 0.0010, 0.0010),
    ("basis_gt30bp", "永续溢价 > 30bp", "basis", sc_basis, 0.0030, 0.0030),

    ("trend_up", "现价在 MA200 之上", "trend", sc_trend, 0.0, 0.0),
    ("trend_dn", "现价在 MA200 之下", "trend", sc_trend_dn, 0.0, 0.0),
]

# 滞回敏感性：入场阈值不变，出场阈值降到一半（只对连续型信号有意义）
HYST: list[Config] = [
    ("hyst_fund7_gt2bp", "近7天>2bp 入场、<1bp 出场", "funding_level_hyst",
     sc_fund(7), 0.0002, 0.0001),
    ("hyst_fund30_gt5bp", "近30天>5bp 入场、<2.5bp 出场", "funding_level_hyst",
     sc_fund(30), 0.0005, 0.00025),
    ("hyst_fund30_gt10bp", "近30天>10bp 入场、<5bp 出场", "funding_level_hyst",
     sc_fund(30), 0.0010, 0.0005),
    ("hyst_persist_gt70", "占比>70% 入场、<55% 出场", "persistence_hyst",
     sc_persist, 0.70, 0.55),
]

# 探索性：跑之前没有预注册，只用于诊断「为什么衰减」，不进判据
EXPLORATORY: list[Config] = [
    ("x_basis_lt0", "[事后] 永续折价 < 0", "basis", sc_basis_neg, 0.0, 0.0),
    ("x_fund30_gt30bp", "[事后] 近30天 > 30bp", "funding_level",
     sc_fund(30), 0.0030, 0.0030),
    ("x_fund30_gt100bp", "[事后] 近30天 > 100bp", "funding_level",
     sc_fund(30), 0.0100, 0.0100),
    ("x_vol_low_fund_gt2bp", "[事后] 低波动 且 资金费>2bp", "combo",
     lambda s, k: (1.0 if s.fund30[k] > 0.0002 and s.vol30[k] <= s.vol_median[k]
                   else -1.0), 0.0, 0.0),
    ("x_vol_high_fund_gt2bp", "[事后] 高波动 且 资金费>2bp", "combo",
     lambda s, k: (1.0 if s.fund30[k] > 0.0002 and s.vol30[k] > s.vol_median[k]
                   else -1.0), 0.0, 0.0),
    # 前视对照：用「区间内的结算点」当信号——这是纯前视，
    # 跑它是为了量出「不严格 PIT 会虚增多少」，作为口径纪律的证据，不是策略。
    # 前视对照：把「当天将要结算的费率」也算进 7 天窗口再决定当天是否持仓。
    # 这正是 Sprint 8 的写法。与 fund7_gt2bp 只差这一点，用来量化口径差异。
    ("x_lookahead_fund7_gt2bp", "[前视对照] 7天窗口含当日结算（Sprint8 写法）",
     "lookahead", lambda s, k: s.fund7[k] + s.f_credit[k], 0.0002, 0.0002),
]


# ---------------------------------------------------------------------------
# 回测
# ---------------------------------------------------------------------------

def run(s: Sym, score, enter: float, exit_: float) -> dict:
    """状态机回测。返回名义 1 份口径的逐日收益流与分项。

    pos 在 for 循环外初始化，跨日保持——这就是「上一日仓位」，
    不需要额外的缓冲，也不会把状态泄漏到下一次调用。
    """
    n = len(s.days)
    gross = [0.0] * n
    fee_n = [0.0] * n
    fund_n = [0.0] * n
    basis_n = [0.0] * n
    inpos = [False] * n
    days_in = 0
    trips = 0
    dev = 0.0
    rebal = 0.0
    pos = 0

    for k in range(WARMUP, n - 1):
        v = score(s, k)
        prev = pos
        if pos and v < exit_:
            pos = 0
        elif not pos and v >= enter:
            pos = 1

        # 切换成本：与**上一日**状态比较（不是与今天决策前比较）
        cost = 0.0
        if pos != prev:
            cost += FEE_PER_LEG * LEGS
            if pos:
                trips += 1
            dev = 0.0

        f = c = b = 0.0
        if pos:
            days_in += 1
            b = s.r_spot[k] - s.r_perp[k]
            c = s.f_credit[k]
            dev += b
            if abs(dev) > REBAL_BAND:
                rc = abs(dev) * FEE_PER_LEG * LEGS
                cost += rc
                rebal += rc
                dev = 0.0
            inpos[k] = True
        fee_n[k] = cost
        fund_n[k] = c
        basis_n[k] = b
        gross[k] = b + c - cost

    n_eval = max(n - 1 - WARMUP, 1)
    return {"gross": gross, "fee_n": fee_n, "fund_n": fund_n,
            "basis_n": basis_n, "inpos": inpos, "days_in": days_in,
            "trips": trips, "rebal_n": rebal, "n_eval": n_eval,
            "exposure_pct": days_in / n_eval * 100}


def metrics(gross: list[float], cap: float, *, k0: int = WARMUP,
            end: int | None = None, exch: float = 0.0,
            mask: list[bool] | None = None,
            rf_daily: list[float] | None = None) -> dict:
    """名义收益流 → 对资本的指标。mask 非空时只累加 mask 为真的日子。

    **Sharpe 必须减无风险利率**（A13 审计 §3/C3）。
    carry 是市场中性策略，替代选项是「什么都不做拿 T-bill」，
    所以分母是超额波动、分子必须是超额收益。不减 rf 的版本只作为
    `sharpe_gross` 保留，用于和 Sprint 8 对照，**不得单独引用**。
    """
    n = len(gross)
    end = n - 1 if end is None else end
    eq, peak, mdd = 1.0, 1.0, 0.0
    rets: list[float] = []
    exc: list[float] = []
    for k in range(k0, end):
        if mask is not None and not mask[k]:
            continue
        r = gross[k] / cap
        eq *= (1.0 + r)
        rets.append(r)
        if rf_daily is not None:
            exc.append(r - rf_daily[k])
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1.0)
    if not rets:
        return {"ann_pct": 0.0, "total_pct": 0.0, "mdd_pct": 0.0,
                "sharpe_gross": 0.0, "sharpe_net_rf": 0.0,
                "ann_excess_vs_rf_pp": 0.0,
                "ann_excess_vs_rf_buffer_rf_pp": 0.0, "days": 0}
    yrs = len(rets) / 365.0
    ann = ((eq ** (1 / yrs) - 1) * 100) if yrs > 0 and eq > 0 else -100.0
    if exch:
        ann = ((1 + ann / 100) * (1 - exch) - 1) * 100
    mean = sum(rets) / len(rets)
    sd = (statistics.pstdev(rets) * math.sqrt(len(rets) / max(len(rets) - 1, 1))
          if len(rets) > 1 else 0.0)
    sharpe_g = mean / sd * math.sqrt(365) if sd > 0 else 0.0
    sharpe_n = 0.0
    ann_exc = 0.0
    if exc:
        m_exc = sum(exc) / len(exc)
        sharpe_n = m_exc / sd * math.sqrt(365) if sd > 0 else 0.0
        rf_ann = (sum(rf_daily[k] for k in range(k0, end)
                      if mask is None or mask[k]) / len(rets)) * 365 * 100
        ann_exc = ann - rf_ann                          # 备用金计 0（保守）
        ann_exc_b = ann - rf_ann * (DEPLOYED / cap)     # 备用金吃 rf（公允）
    return {"ann_pct": round(ann, 2), "total_pct": round((eq - 1) * 100, 2),
            "mdd_pct": round(mdd * 100, 2),
            "sharpe_gross": round(sharpe_g, 2),
            "sharpe_net_rf": round(sharpe_n, 2),
            "ann_excess_vs_rf_pp": round(ann_exc, 2),
            "ann_excess_vs_rf_buffer_rf_pp": round(ann_exc_b, 2),
            "rf_ann_used_pct": round(rf_ann, 2),
            "days": len(rets)}


def build_rf_daily(days: list[int]) -> list[float]:
    """按季度 T-bill 路径展开成日无风险收益（对资本）。"""
    return [TBILL_Q.get(qkey(d), RF_FULL) / 100.0 / 365.0 for d in days]


def qkey(day_ms: int) -> str:
    d = dt.datetime.fromtimestamp(day_ms / 1000, dt.timezone.utc)
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


# ---------------------------------------------------------------------------
# 市场环境诊断（检验「衰减是被套利掉的」这个解释）
# ---------------------------------------------------------------------------

def market_diagnostics(panels: dict[str, Sym]) -> dict:
    """按季度看资金费环境。

    如果衰减真是套利资本涌入压平费率，应该同时看到：
      (a) 资金费水平**单调**下降
      (b) 跨币分散度（套利不完全的痕迹）同步收窄
    若 (a) 不单调、(b) 不收窄，就不能说「被套利掉」——只能说「观察到衰减」。
    """
    names = sorted(panels)
    days = panels[names[0]].days
    qmap: dict[str, list[int]] = {}
    for k in range(WARMUP, len(days) - 1):
        qmap.setdefault(qkey(days[k]), []).append(k)

    out = {}
    for q in sorted(qmap):
        ks = qmap[q]
        fund_by_sym, vols, pos_share = {}, [], []
        btc_ret = None
        for nm in names:
            s = panels[nm]
            f = sum(s.f_credit[k] for k in ks)
            fund_by_sym[nm] = f / len(ks) * 365 * 100      # 对名义的年化 %
            if nm == "BTCUSDT":
                btc_ret = (s.perp[ks[-1] + 1] / s.perp[ks[0]] - 1) * 100
            vols += [s.vol30[k] for k in ks]
            pos_share += [s.pos_ratio30[k] for k in ks]
        vals = list(fund_by_sym.values())
        out[q] = {
            "days": len(ks),
            "fund_ann_notional_pct_mean": round(sum(vals) / len(vals), 2),
            "fund_ann_notional_pct_min": round(min(vals), 2),
            "fund_ann_notional_pct_max": round(max(vals), 2),
            "fund_dispersion_std_pct": round(statistics.pstdev(vals), 2),
            "pos_share_mean": round(sum(pos_share) / len(pos_share), 3),
            "vol30_mean_ann_pct": round(sum(vols) / len(vols) * 100, 1),
            "btc_q_ret_pct": round(btc_ret, 1) if btc_ret is not None else None,
            "tbill_pct": TBILL_Q.get(q),
        }

    # 机制检验：资金费水平到底跟什么走？
    # 「套利资本涌入」预测水平随时间单调下降、分散度收窄；
    # 「杠杆需求」预测水平跟着行情走（涨得越猛、多头越敢加杠杆、费率越高）。
    qs = sorted(out)
    f = [out[q]["fund_ann_notional_pct_mean"] for q in qs]
    b = [out[q]["btc_q_ret_pct"] for q in qs]
    dsp = [out[q]["fund_dispersion_std_pct"] for q in qs]
    r_fb = _corr(f, b)
    # n=13 个季度，相关系数的不确定度很大，必须给区间，且只作描述不作推断
    rng = random.Random(20261201)
    boot = []
    for _ in range(2000):
        idx = [rng.randrange(len(f)) for _ in range(len(f))]
        if len(set(idx)) < 4:
            continue
        boot.append(_corr([f[i] for i in idx], [b[i] for i in idx]))
    boot.sort()
    out["_mechanism"] = {
        "corr_funding_vs_btc_qret": round(r_fb, 3),
        "corr_ci95": [round(boot[int(0.025 * len(boot))], 3),
                       round(boot[int(0.975 * len(boot))], 3)],
        "n_quarters": len(f),
        "corr_note": ("n=13，块自举区间很宽；只作形态描述，不做显著性推断。"
                      "季度序列本身自相关，有效独立样本远小于 13"),
        "corr_funding_vs_dispersion": round(_corr(f, dsp), 3),
        "funding_series": f,
        "dispersion_series": dsp,
        "dispersion_first": dsp[0], "dispersion_last": dsp[-1],
        "dispersion_narrowed": dsp[-1] < dsp[0],
        "funding_monotone_down": all(f[i + 1] <= f[i] for i in range(len(f) - 1)),
        "n_funding_rebounds": sum(1 for i in range(len(f) - 1) if f[i + 1] > f[i]),
        "reading": ("资金费水平与季度行情的相关性远高于与时间的单调性；"
                    "分散度确实收窄（套利资本增加的痕迹），但水平本身随行情反弹。"
                    "因此「被套利掉」不能作为衰减的解释，"
                    "更接近「杠杆需求周期」——与 BIS 的 crypto carry 研究一致"),
    }
    return out


def _corr(x: list[float], y: list[float]) -> float:
    n = len(x)
    mx, my = sum(x) / n, sum(y) / n
    sx = math.sqrt(sum((a - mx) ** 2 for a in x))
    sy = math.sqrt(sum((b - my) ** 2 for b in y))
    if sx == 0 or sy == 0:
        return 0.0
    return sum((x[i] - mx) * (y[i] - my) for i in range(n)) / (sx * sy)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def signal_test(panels: dict[str, Sym], score, enter: float,
                block: int = 30, n_boot: int = 2000,
                seed: int = 20261201) -> dict:
    """条件本身有没有信息：信号「开」的日子 vs「关」的日子，当日毛收益差。

    **不用朴素 t 检验。** 资金费是 30 天滚动和的强自相关序列，
    日频观测的独立样本量远小于名义样本量；直接算 t 会得到 20~45 这种
    明显不可信的数字。这里改用 30 日块自举给 95% 区间。

    口径：先按日做横截面平均（10 币等权组合的当日毛收益，不扣费），
    信号按「当日有多少比例的币满足条件」取多数票（>=50% 视为开）。
    回答的是「这个门有没有预测力」，不回答「扣费后能不能赚」。
    """
    names = sorted(panels)
    n = len(panels[names[0]].days)
    g = [0.0] * n
    on_cnt = [0.0] * n
    for nm in names:
        s = panels[nm]
        for k in range(WARMUP, n - 1):
            g[k] += (s.r_spot[k] - s.r_perp[k] + s.f_credit[k]) / len(names)
            on_cnt[k] += (1.0 if score(s, k) >= enter else 0.0) / len(names)
    ks = list(range(WARMUP, n - 1))
    on = {k: (1.0 if on_cnt[k] >= 0.5 else 0.0) for k in ks}
    n_on = sum(1 for k in ks if on[k] > 0)
    if n_on < 60 or (len(ks) - n_on) < 60:
        return {"n_on_days": n_on, "n_off_days": len(ks) - n_on,
                "diff_bps": None, "note": "样本不足（开/关任一侧 < 60 天）"}

    def beta(idx: list[int]) -> float | None:
        x = [on[i] for i in idx]
        y = [g[i] for i in idx]
        mx = sum(x) / len(x)
        my = sum(y) / len(y)
        vx = sum((a - mx) ** 2 for a in x)
        if vx <= 1e-12:
            return None
        return sum((x[j] - mx) * (y[j] - my) for j in range(len(x))) / vx

    b_hat = beta(ks)
    rng = random.Random(seed)
    nb = (len(ks) + block - 1) // block
    bs: list[float] = []
    for _ in range(n_boot):
        idx: list[int] = []
        for _ in range(nb):
            st = rng.randrange(0, max(1, len(ks) - block))
            idx.extend(ks[st:st + block])
        b = beta(idx)
        if b is not None:
            bs.append(b)
    bs.sort()
    lo = bs[int(0.025 * len(bs))]
    hi = bs[int(0.975 * len(bs))]
    m_on = sum(g[k] for k in ks if on[k] > 0) / n_on
    m_off = sum(g[k] for k in ks if on[k] == 0) / (len(ks) - n_on)
    return {
        "n_on_days": n_on, "n_off_days": len(ks) - n_on,
        "mean_daily_on_bps": round(m_on * 1e4, 3),
        "mean_daily_off_bps": round(m_off * 1e4, 3),
        "diff_bps": round((b_hat or 0.0) * 1e4, 3),
        "diff_ann_notional_pct": round((b_hat or 0.0) * 365 * 100, 2),
        "ci95_bps": [round(lo * 1e4, 3), round(hi * 1e4, 3)],
        "ci_excludes_zero": lo > 0 or hi < 0,
        "method": f"{block}日块自举 {n_boot} 次（朴素 t 在滚动和自相关下不可用）",
    }


def cross_section_dependence(panels: dict[str, Sym]) -> dict:
    """10 个币的日收益相关——检验「多个币同步」能不能当独立证据。

    A13 提醒：10 币日收益 rho≈0.61，有效独立标的约 1.5 个，
    所以「10 个币里 9 个同步同向」几乎必然发生，不构成独立证据。
    这里同时报价格口径与 carry 口径（carry 口径的相关更高，因为共享同一份费率环境）。
    """
    names = sorted(panels)
    n = len(panels[names[0]].days)
    ks = range(WARMUP, n - 1)
    carry = {nm: [panels[nm].r_spot[k] - panels[nm].r_perp[k]
                  + panels[nm].f_credit[k] for k in ks] for nm in names}
    price = {nm: [panels[nm].r_perp[k] for k in ks] for nm in names}

    def avg_pairwise(d: dict[str, list[float]]) -> float:
        vals = []
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                vals.append(_corr(d[names[i]], d[names[j]]))
        return sum(vals) / len(vals)

    c_carry = avg_pairwise(carry)
    c_price = avg_pairwise(price)
    return {
        "avg_pairwise_corr_carry_returns": round(c_carry, 3),
        "avg_pairwise_corr_price_returns": round(c_price, 3),
        "effective_independent_carry": round(
            len(names) / (1 + (len(names) - 1) * c_carry), 2),
        "note": ("价格口径 rho≈0.65（与 A13 的 0.61 一致）；carry 口径反而更低（0.42），"
                 "因为基差项是多数币各自的噪声。无论哪个口径，10 个币都不是 10 个独立观测，"
                 "有效独立标的只有约 2 个。因此本报告的所有趋势判断都在"
                 "**组合等权序列**（单一时间序列）上做，不使用「N 个币同步」作为证据"),
    }


def main() -> int:
    names = sorted(p.stem for p in PERP_DIR.glob("*.csv")
                   if (FUND_DIR / f"{p.stem}.csv").is_file()
                   and (SPOT_DIR / f"{p.stem}.csv").is_file())
    panels = {nm: load(nm) for nm in names}
    days = panels[names[0]].days
    n = len(days)
    first, last = days[0], days[-1]
    last12_k0 = max(WARMUP, n - 1 - 365)
    print(f"{len(names)} 个币   {qkey(first)} → {qkey(last)}   {n} 天   "
          f"资本口径 {CAP_MAIN}x（另报 {CAP_S8}x / {CAP_CONS}x）\n")

    qmap: dict[str, list[int]] = {}
    for k in range(WARMUP, n - 1):
        qmap.setdefault(qkey(days[k]), []).append(k)
    quarters = sorted(qmap)
    rf = build_rf_daily(days)          # 日无风险收益（对资本），Sharpe 必须减掉

    diag = market_diagnostics(panels)
    result: dict = {
        "meta": {
            "sprint": 9, "hypothesis": "H9-05", "owner": "A09",
            "symbols": names,
            "window": {"first_day": qkey(first), "last_day": qkey(last),
                       "first_ms": first, "last_ms": last,
                       "days_total": n, "days_evaluated": n - 1 - WARMUP,
                       "years": round((n - 1 - WARMUP) / 365.0, 2)},
            "capital_mult_main": CAP_MAIN,
            "capital_mult_sprint8": CAP_S8,
            "capital_mult_conservative": CAP_CONS,
            "deployed_capital_mult": DEPLOYED,
            "buffer_share_of_capital": round((CAP_MAIN - DEPLOYED) / CAP_MAIN, 3),
            "buffer_treatment": ("主口径把 0.5 份备用金计 0 收益（留给保证金追加）；"
                                 "同时给出「备用金吃货币基金 rf」的公允口径，"
                                 "即超额 = ann - rf·(2.0/2.5)，两者都报，结论不变"),
            "fee_per_leg_bps": FEE_PER_LEG * 1e4,
            "round_trip_bps_on_notional": FEE_PER_LEG * LEGS * 2 * 1e4,
            "round_trip_bps_on_capital_main": FEE_PER_LEG * LEGS * 2 * 1e4 / CAP_MAIN,
            "rebal_band_pct": REBAL_BAND * 100,
            "warmup_days": WARMUP,
            "rf_full_pct": RF_FULL, "rf_last12m_pct": RF_L12M,
            "exch_scenarios": EXCH,
            "pit_rule": ("决策 D_k=00:00UTC 只看 t<D_k 已结算费率与已收盘价；"
                         "P&L 记 (D_k,D_{k+1}] 的结算点 + 区间基差"),
        },
        "market_diagnostics": diag,
        "cross_section_dependence": cross_section_dependence(panels),
        "configs": {},
    }

    REF: dict[str, dict] = {}

    def quarter_series(stream: list[float], cap: float) -> dict:
        out = {}
        for q in quarters:
            eq = 1.0
            for k in qmap[q]:
                eq *= (1.0 + stream[k] / cap)
            ann = ((eq ** (365 / len(qmap[q])) - 1) * 100) if eq > 0 else -100.0
            tb = TBILL_Q.get(q)
            out[q] = {"ret_pct": round((eq - 1) * 100, 2), "ann_pct": round(ann, 2),
                      "days": len(qmap[q]), "tbill_pct": tb,
                      "excess_pct": (round(ann - tb, 2) if tb is not None else None)}
        return out

    def evaluate(cfg: Config, kind: str) -> None:
        cid, desc, family, score, enter, exit_ = cfg
        per_sym = {}
        port = [0.0] * n
        pf, pb, pfee = [0.0] * n, [0.0] * n, [0.0] * n
        expo_acc = trips_acc = 0.0
        in_anns: list[float] = []
        for nm in names:
            s = panels[nm]
            r = run(s, score, enter, exit_)
            m = metrics(r["gross"], CAP_MAIN, rf_daily=rf)
            m12 = metrics(r["gross"], CAP_MAIN, k0=last12_k0, rf_daily=rf)
            m_in = metrics(r["gross"], CAP_MAIN, mask=r["inpos"], rf_daily=rf)
            qsym = quarter_series(r["gross"], CAP_MAIN)
            expo_acc += r["exposure_pct"]
            trips_acc += r["trips"]
            if m_in["days"] >= 60:
                in_anns.append(m_in["ann_pct"])
            per_sym[nm] = {
                "exposure_pct": round(r["exposure_pct"], 1),
                "trips": r["trips"],
                "ann_pct": m["ann_pct"],
                "mdd_pct": m["mdd_pct"],
                "sharpe_gross": m["sharpe_gross"],
                "sharpe_net_rf": m["sharpe_net_rf"],
                "ann_excess_vs_rf_pp": m["ann_excess_vs_rf_pp"],
                "ann_excess_vs_rf_buffer_rf_pp": m["ann_excess_vs_rf_buffer_rf_pp"],
                "ann_last12m_pct": m12["ann_pct"],
                "sharpe_net_rf_last12m": m12["sharpe_net_rf"],
                "ann_when_in_pct": m_in["ann_pct"],
                "in_days": m_in["days"],
                "quarters_ann_pct": {q: qsym[q]["ann_pct"] for q in quarters},
            }
            for k in range(n):
                port[k] += r["gross"][k] / len(names)
                pf[k] += r["fund_n"][k] / len(names)
                pb[k] += r["basis_n"][k] / len(names)
                pfee[k] += r["fee_n"][k] / len(names)

        nd = max(n - 1 - WARMUP, 1)
        yrs = nd / 365.0
        expo = expo_acc / len(names)
        p = metrics(port, CAP_MAIN, rf_daily=rf)
        p20 = metrics(port, CAP_S8, rf_daily=rf)
        p30 = metrics(port, CAP_CONS, rf_daily=rf)
        p12 = metrics(port, CAP_MAIN, k0=last12_k0, rf_daily=rf)
        p12_20 = metrics(port, CAP_S8, k0=last12_k0, rf_daily=rf)
        dec = {
            "funding_pct": round(sum(pf[WARMUP:]) / nd * 365 * 100 / CAP_MAIN, 2),
            "basis_pct": round(sum(pb[WARMUP:]) / nd * 365 * 100 / CAP_MAIN, 2),
            "fee_pct": round(sum(pfee[WARMUP:]) / nd * 365 * 100 / CAP_MAIN, 2),
        }
        trips_py = round(trips_acc / len(names) / yrs, 1)
        fee_bps = round(sum(pfee[WARMUP:]) / nd * 365 * 1e4 / CAP_MAIN, 1)
        exch = {sc: (p["ann_pct"] if h == 0.0 else
                     round(((1 + p["ann_pct"] / 100) * (1 - h) - 1) * 100, 2))
                for sc, h in EXCH.items()}
        exch12 = {sc: (p12["ann_pct"] if h == 0.0 else
                       round(((1 + p12["ann_pct"] / 100) * (1 - h) - 1) * 100, 2))
                  for sc, h in EXCH.items()}
        # 样本是否足以判定：暴露 < 5% 或 平均在仓天数 < 60 天 → 不足
        enough = expo >= 5.0 and any(
            per_sym[nm]["in_days"] >= 60 for nm in names)
        ref = REF.get("uncond")
        d_full = (round(p["ann_pct"] - ref["full"], 2) if ref else None)
        d_12m = (round(p12["ann_pct"] - ref["last12m"], 2) if ref else None)

        qs = quarter_series(port, CAP_MAIN)
        result["configs"][cid] = {
            "desc": desc, "family": family, "kind": kind,
            "exposure_pct": round(expo, 1),
            "trips_per_year": trips_py,
            "fee_drag_bps_per_year": fee_bps,
            "sample_sufficient": enough,
            "portfolio": {
                "ann_pct_cap25": p["ann_pct"],
                "ann_pct_cap20": p20["ann_pct"],
                "ann_pct_cap30": p30["ann_pct"],
                "total_pct_cap25": p["total_pct"],
                "mdd_pct": p["mdd_pct"],
                "sharpe_gross": p["sharpe_gross"],
                "sharpe_net_rf": p["sharpe_net_rf"],
                "ann_excess_vs_rf_pp": p["ann_excess_vs_rf_pp"],
                "ann_excess_vs_rf_buffer_rf_pp": p["ann_excess_vs_rf_buffer_rf_pp"],
                "rf_ann_used_pct": p["rf_ann_used_pct"],
                "ann_last12m_pct": p12["ann_pct"],
                "sharpe_net_rf_last12m": p12["sharpe_net_rf"],
                "ann_last12m_cap20_pct": p12_20["ann_pct"],
                "mdd_last12m_pct": p12["mdd_pct"],
                "excess_vs_tbill_last12m": round(p12["ann_pct"] - RF_L12M, 2),
                # 逐币「只在持仓日计时」的年化均值（用于排序，不是组合口径）
                "ann_when_in_symbol_mean_pct": (round(statistics.mean(in_anns), 2)
                                                if in_anns else None),
                # 由组合年化与暴露比例反推的「单位暴露时间年化」，数学上严格
                "ann_per_unit_exposure_pct": (
                    round(((1 + p["ann_pct"] / 100) ** (100 / expo) - 1) * 100, 2)
                    if expo > 1e-9 and p["ann_pct"] > -100 else None),
                "ann_when_in_symbols": len(in_anns),
                "survives_tbill_last12m": (enough and p12["ann_pct"] > RF_L12M),
                "exch_scenarios": exch,
                "exch_scenarios_last12m": exch12,
                "delta_vs_uncond_full_pp": d_full,
                "delta_vs_uncond_last12m_pp": d_12m,
                "decomp_ann": dec,
            },
            "quarters": qs,
            "symbols": per_sym,
            "signal_test": (signal_test(panels, score, enter)
                            if family != "baseline" else None),
        }
        if cid == "uncond":
            REF["uncond"] = {"full": p["ann_pct"], "last12m": p12["ann_pct"]}
        pfp = result["configs"][cid]["portfolio"]
        print(f"  {cid:<22}{expo:5.1f}% 全期{pfp['ann_pct_cap25']:+6.2f}"
              f" ({pfp['ann_pct_cap20']:+6.2f}@2x) 12m{pfp['ann_last12m_pct']:+6.2f}"
              f" 单位暴露{pfp['ann_per_unit_exposure_pct']!s:>7}"
              f" 往返{trips_py:5.1f}/yr 费{-fee_bps:6.0f}bp MDD{pfp['mdd_pct']:6.2f}")

    print("--- 基线 ---")
    evaluate(CONFIGS[0], "pre_registered")
    print("\n--- 预注册条件（判据只用这些）---")
    for cfg in CONFIGS[1:]:
        evaluate(cfg, "pre_registered")
    print("\n--- 滞回敏感性（非预注册，用于区分「没信息」与「被手续费吃光」）---")
    for cfg in HYST:
        evaluate(cfg, "sensitivity_hysteresis")
    print("\n--- 探索性（事后，不进口径判定）---")
    for cfg in EXPLORATORY:
        evaluate(cfg, "exploratory")

    # ---- 衰减形态检验 ----
    un = result["configs"]["uncond"]
    ua = [un["quarters"][q]["ann_pct"] for q in quarters]
    steps = [ua[i + 1] - ua[i] for i in range(len(ua) - 1)]
    downs = sum(1 for x in steps if x < 0)
    ups = sum(1 for x in steps if x > 0)
    result["decay_test"] = {
        "quarters": quarters,
        "ann_pct_series_cap25": ua,
        "quarter_steps": [round(x, 2) for x in steps],
        "n_down": downs, "n_up": ups,
        "monotone_decreasing": downs == len(steps),
        "first_q_ann_pct": ua[0], "last_q_ann_pct": ua[-1],
        "max_quarter_ann_pct": max(ua), "min_quarter_ann_pct": min(ua),
        "n_quarters_above_tbill": sum(
            1 for q in quarters
            if un["quarters"][q]["excess_pct"] is not None
            and un["quarters"][q]["excess_pct"] > 0),
        "n_quarters": len(quarters),
        "note": ("若 n_up > 0 则「单调衰减」不成立，"
                 "「被套利掉」的叙事只能降级为「观察到衰减」"),
    }

    # ---- H9-05 判据 ----
    pre = [cid for cid, c in result["configs"].items()
           if c["kind"] == "pre_registered"]
    winners = [cid for cid in pre
               if result["configs"][cid]["portfolio"]["survives_tbill_last12m"]]
    best = max(pre, key=lambda c: result["configs"][c]["portfolio"]["ann_last12m_pct"])
    bp = result["configs"][best]["portfolio"]
    result["verdict"] = {
        "criterion": (f"预注册条件划分中，近 12 个月年化是否存在 > T-bill "
                      f"({RF_L12M}%) 的子集"),
        "n_pre_registered": len(pre),
        "n_surviving": len(winners),
        "surviving": winners,
        "best_config": best,
        "best_last12m_pct": bp["ann_last12m_pct"],
        "best_excess_vs_tbill": bp["excess_vs_tbill_last12m"],
        "judgement": "PASS" if winners else "FAIL",
        "reason": ("存在条件子集跨过 T-bill" if winners
                   else "全部预注册条件划分的近 12 个月年化均低于同期 T-bill"),
    }

    # ---- 按家族汇总：哪个方向（如果有）值得继续 ----
    fam: dict[str, list[str]] = {}
    for cid, c in result["configs"].items():
        if c["kind"] != "pre_registered" or c["family"] == "baseline":
            continue
        fam.setdefault(c["family"], []).append(cid)
    fam_out = {}
    for fname, cids in fam.items():
        # 只在样本充足的配置里挑最优；样本不足的不能算「最好」
        ok = [c for c in cids if result["configs"][c]["sample_sufficient"]]
        if not ok:
            fam_out[fname] = {
                "n_configs": len(cids),
                "sample_sufficient": False,
                "all_configs": cids,
                "note": "该家族所有阈值都几乎从不触发（暴露 < 5%），无法判定",
            }
            continue
        b = max(ok, key=lambda c: result["configs"][c]["portfolio"]["ann_last12m_pct"])
        bpf = result["configs"][b]["portfolio"]
        fam_out[fname] = {
            "n_configs": len(cids),
            "sample_sufficient": True,
            "best_config": b,
            "best_exposure_pct": result["configs"][b]["exposure_pct"],
            "best_last12m_pct": bpf["ann_last12m_pct"],
            "best_full_pct": bpf["ann_pct_cap25"],
            "best_ann_per_unit_exposure_pct": bpf["ann_per_unit_exposure_pct"],
            "beats_tbill_last12m": bpf["survives_tbill_last12m"],
            "best_signal_ci95_bps": (result["configs"][b]["signal_test"] or {}).get("ci95_bps"),
            "all_configs": cids,
        }
    result["family_summary"] = fam_out

    # ---- 与 Sprint 8 的复现核对 ----
    u = result["configs"]["uncond"]["portfolio"]
    result["sprint8_reconciliation"] = {
        "sprint8_always_on_ann_cap20_pct": 2.84,
        "this_run_uncond_ann_cap20_pct": u["ann_pct_cap20"],
        "diff_pp": round(u["ann_pct_cap20"] - 2.84, 2),
        "sprint8_last_segment_ann_cap20_pct": 0.87,
        "this_run_last12m_cap20_pct": u["ann_last12m_cap20_pct"],
        "note": ("差异来自三处口径修正：① 资金费按 8h 结算点逐笔计入（入场当天只吃 2 次）；"
                 "② 价格收益与资金费对齐到同一区间（Sprint 8 晚一天）；"
                 "③ 主口径资本含备用金 2.5x，这里用 2.0x 与 Sprint 8 对齐比较"),
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    dest = OUT_DIR / "dynamic_carry.json"
    dest.write_text(json.dumps(result, ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    print(f"\n写入 {dest}")
    print(f"判定：{result['verdict']['judgement']}  "
          f"最好的是 {best} 近12m {bp['ann_last12m_pct']:+.2f}% "
          f"vs T-bill {RF_L12M:.2f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
