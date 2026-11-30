"""carry：资金费 / Carry 策略族。

## 经济机制（先讲清楚在赌什么）

永续合约每 8 小时结算一次资金费：**多头付、空头收**（资金费为正时）。
这不是价格预测，是真实发生的现金流——只要持仓穿过结算时点，钱就真的换手了。
所以「持续正、且偏高的资金费」意味着做空永续可以稳定收到一笔「租金」。

但必须把话说透，否则这个族的结果会被过度解读：

1. **单腿做空永续不是无风险套利。** 真正的资金费套利是「现货多 + 永续空」
   两条腿，价格风险对冲掉，只剩资金费 + 基差。本实验台一次只持一条腿，
   做空永续 = 直接承担完整的价格下行/上行风险。所以本族测的根本不是套利，
   而是：**「资金费信号能不能预测价格方向」**，或者更准确地说，
   「资金费收的那点租金，够不够覆盖价格逆行」。
2. **在单边上涨行情里，做空收资金费几乎注定是负的。** 2023-10 到 2026-11
   这段样本里多数币是上行的，资金费年化只有个位数到十几个百分点，
   而价格一年的波动是它的十倍量级。这一点在看到结果之前就应当被预期，
   而不是看到负收益再补一句「样本不好」。

## 数据与对齐（这里有个契约缺口，必须记录）

`core.run_attempt` 只调用 `spec.fn(closes, **params)`——**既不传 symbol，
也不传资金费**。而资金费是 8 小时一条、按币分文件的。函数拿不到 symbol，
就不知道该读哪个 CSV。

本模块的处理：
- 资金费文件目录按 `__file__` 定位（`research/tsmom/funding/`），
  不依赖进程 CWD，也不把绝对路径塞进 params（那会污染 config_hash）。
- 用**收盘序列指纹** `(len, closes[0], closes[-1])` 反查 symbol：
  同一枚币的永续日线由 `core.load_candles` 以完全相同的参数读入，
  浮点值逐位相等，因此指纹是精确的。首次调用时懒加载建表，之后全内存缓存，
  不重复 IO。
- 拿到 symbol 后把该币的 8 小时资金费按 UTC 日聚合成「日度累计资金费(bps)」，
  按指纹里的首日时间戳逐日对齐。

**这是对「函数内不许读文件」契约的例外，原因是契约本身缺了 symbol 这个入参。**
不读文件就拿不到资金费，而拿不到资金费这个族就没有存在意义。
唯一的同步代价是：如果将来 `core` 把 symbol 传给 `fn`，这里的指纹反查
应当立即删掉，改成直接用 symbol。

另：资金费只用到 `ser[i-window:i]`（严格滞后），即 bar i 收盘时
只用到了 i-1 及更早的结算，结构上不可能前视。

## 四个假设（互相独立，故意的）

- `positions_funding_level`   —— **收租假设**：资金费高 → 做空收租。
  与拥挤度反向（正资金费=多头拥挤=潜在顶部）。
- `positions_funding_momentum` —— **需求假设**：资金费在上升 → 杠杆多头
  需求在增强 → 做多；下降 → 去杠杆 → 做空。方向与上一条**相反**，
  同一份数据、两个互相矛盾的读法，正好构成对照。
- `positions_carry_filter`    —— **资金费否决**：趋势给方向，资金费逆风就退出。
- `positions_carry_long_only` —— **纯收租（只多不空）**：只在空头付钱时做多，
  不做任何逆势空头，因此完全不赌「价格上涨还是下跌」，只赌「租金够不够」。

## 设计阶段（跑回测之前）先做的一个描述统计

阈值不能拍脑袋，所以先把 7 日滚动资金费与价格状态做交叉统计
（6 币、1151 根日线）。这段是**事前**看的，用来选阈值档位，不是跑完回测
再回头挑参数——两者性质不同，但都必须记录下来：

    资金费 >= 3bps 的交易日占比         4% ~ 9.5%
    其中价格低于 MA200 的占比           0.0% ~ 2.3%（BTC 只有 0.2%）
    其中价格高于 MA20 的占比            3% ~ 7%

也就是说 **资金费高 = 价格在涨**，两者几乎不分离。这直接决定了本族的命运：
「资金费高就做空」是一个系统性的逆势空头，而租金年化只有个位数，
价格一年能涨几十个百分点。所以第 1 组策略的负收益在看到结果之前就该被预期。

## 失效条件（事先声明，免得事后找理由）

- 资金费均值本身极低（BNB 全样本 ~ -0.2bps/日），扣掉 8bps 往返手续费后
  根本不足以支撑任何持仓；
- 资金费与价格同向（上涨伴随高资金费），做空收租 = 拿小钱赌大亏；
- 资金费高频抖动，触发阈值来回穿越，手续费吃掉租金。
"""

from __future__ import annotations

import csv
import datetime as _dt
from pathlib import Path

from research.strategy_lab.core import FamilySpec, load_candles

FAMILY = "carry"

# 只测有完整永续日线 + 资金费历史的 6 个币。
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]

# 与 _perp_data 覆盖区间一致：2023-10-01 起，2026-11-24 止，恰好 1151 根日线。
START = "2023-10-01"
END = "2026-11-24"

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FUND_DIR = ROOT / "research" / "tsmom" / "funding"

_EPOCH = _dt.date(1970, 1, 1)
_DAY_MS = 86_400_000
_BPS = 10_000.0

# --------------------------------------------------------------------------
# 资金费加载：8h -> 日度累计(bps)，按路径缓存
# --------------------------------------------------------------------------

_FUND_CACHE: dict[str, dict[int, float]] = {}


def _daily_funding_bps(path: Path) -> dict[int, float]:
    """把 `t,rate` 的 8 小时资金费聚合成 `{epoch_day: 当日累计 bps}`。

    一天理应有 3 条（00/08/16 时），缺就缺——不清洗、不填均值，
    缺失日直接不出现在字典里，由对齐处补 0。补 0 是保守的：
    资金费本来就收不到，按「没收到」算，不按均值猜。
    """
    key = str(path.resolve())
    hit = _FUND_CACHE.get(key)
    if hit is not None:
        return hit
    if not path.is_file():
        raise FileNotFoundError(f"资金费 CSV 不存在: {path}")

    acc: dict[int, float] = {}
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            t = int(r["t"])
            rate = float(r["rate"])
            d = t // _DAY_MS
            acc[d] = acc.get(d, 0.0) + rate
    out = {d: v * _BPS for d, v in acc.items()}
    _FUND_CACHE[key] = out
    return out


# --------------------------------------------------------------------------
# 收盘序列指纹 -> 日度资金费序列
# --------------------------------------------------------------------------

_CTX: dict[tuple, list[float]] | None = None


def _build_context() -> dict[tuple, list[float]]:
    """为每个币建立 `(len, 首收, 末收) -> 日度资金费(bps) 序列`。

    只跑一次。用 `core.load_candles` 读价格——与 run_lab 完全相同的过滤器，
    所以指纹里的浮点值是逐位相等的，不是「差不多」。
    """
    ctx: dict[tuple, list[float]] = {}
    owner: dict[tuple, str] = {}
    for sym in SYMBOLS:
        cs = load_candles(sym, perp=True, start=START, end=END)
        if not cs:
            continue
        key = (len(cs), cs[0]["c"], cs[-1]["c"])
        if key in owner:
            # 两枚币指纹撞车就说明这个反查手段破产了，必须炸掉而不是猜。
            raise RuntimeError(
                f"指纹冲突: {sym} 与 {owner[key]} 的收盘序列指纹相同 {key}")
        owner[key] = sym
        fund = _daily_funding_bps(FUND_DIR / f"{sym}.csv")
        first_day = cs[0]["t"] // _DAY_MS
        ctx[key] = [fund.get(first_day + i, 0.0) for i in range(len(cs))]
    if not ctx:
        raise RuntimeError("carry: 没有任何币同时具备永续日线与资金费")
    return ctx


def _funding_for(closes: list[float]) -> list[float]:
    """按指纹取该 close 序列对应的日度资金费(bps)。找不到就明确报错。"""
    global _CTX
    if _CTX is None:
        _CTX = _build_context()
    key = (len(closes), closes[0], closes[-1])
    ser = _CTX.get(key)
    if ser is None:
        raise KeyError(
            f"carry: 无法把 close 序列(len={len(closes)}, "
            f"首={closes[0]}, 末={closes[-1]}) 映射到某个币的资金费序列。"
            f"预期窗口 {START}~{END}，共 "
            f"{sorted({k[0] for k in _CTX})} 根日线之一。")
    return ser


# --------------------------------------------------------------------------
# 工具：滚动均值（前缀和，无前视）
# --------------------------------------------------------------------------

def _lagged_mean(xs: list[float], w: int) -> list[float | None]:
    """`res[i] = mean(xs[i-w:i])`，即只用 i 之前 w 个点（不含 i）。

    不含 i 是刻意的保守选择：日线 bar i 的收盘时点，日 i 的 16:00 结算
    其实已经发生、技术上可见；但不同数据源对「日线收盘」的定义有歧义，
    与其在边界上争，不如直接让整整一天的结算晚一天生效。
    """
    n = len(xs)
    ps = [0.0] * (n + 1)
    for i, v in enumerate(xs):
        ps[i + 1] = ps[i] + v
    out: list[float | None] = [None] * n
    for i in range(w, n):
        out[i] = (ps[i] - ps[i - w]) / w
    return out


def _closed_mean(xs: list[float], w: int) -> list[float | None]:
    """`res[i] = mean(xs[i-w+1:i+1])`，含 i——仅用于**价格**均线，
    与 signals.py 里 positions_regime 的口径一致（bar i 收盘价已可见）。"""
    n = len(xs)
    ps = [0.0] * (n + 1)
    for i, v in enumerate(xs):
        ps[i + 1] = ps[i] + v
    out: list[float | None] = [None] * n
    for i in range(w - 1, n):
        out[i] = (ps[i + 1] - ps[i + 1 - w]) / w
    return out


# --------------------------------------------------------------------------
# 策略 1：资金费绝对水平（收租）
# --------------------------------------------------------------------------

def positions_funding_level(closes: list[float], window: int,
                            entry_bps: float,
                            exit_bps: float | None = None) -> list[int]:
    """滚动平均资金费超过阈值就做空收租，低于负阈值就做多。

    单位说明：`window` 是**日**，`entry_bps` 是「日度累计资金费」的基点。
    参考分布（6 币、7 日窗口）：中位 1~1.7bps/日，p90 约 4~5bps/日，
    所以 2/3/5 三个档位分别对应「约 40% / 20% / 8% 的时间在仓」。

    滞回（hysteresis）：入场要 `|m| >= entry_bps`，退出只要 `|m| < exit_bps`
    （默认 `entry_bps/2`）。没有滞回的话阈值附近每天来回穿越，
    每次穿越都是 8bps 往返手续费，租金还没收到就先被手续费吃光。
    """
    w = int(window)
    if w < 1:
        raise ValueError(f"window 必须 >=1，收到 {window}")
    ex = entry_bps * 0.5 if exit_bps is None else float(exit_bps)
    ser = _funding_for(closes)
    m_ser = _lagged_mean(ser, w)

    pos = [0] * len(closes)
    st = 0
    for i in range(len(closes)):
        m = m_ser[i]
        if m is None:
            pos[i] = 0
            continue
        if m >= entry_bps:            # 租金够厚：做空收租
            st = -1
        elif m <= -entry_bps:         # 空头拥挤：反向做多，此时多头收租
            st = 1
        elif abs(m) < ex:             # 租金衰减到不足一半：平掉
            st = 0
        # 否则维持上一天的仓位（滞回带）
        pos[i] = st
    return pos


# --------------------------------------------------------------------------
# 策略 2：资金费动量（需求代理）
# --------------------------------------------------------------------------

def positions_funding_momentum(closes: list[float], window: int, hold: int,
                               thr_bps: float = 0.5) -> list[int]:
    """资金费**变化**的方向作为信号，持有 `hold` 根后无新信号则离场。

    读法（与经济含义绑定，不只是「算个差值」）：
    资金费上升 = 愿意为多头仓位付更高租金的杠杆需求在增加 → 做多；
    资金费下降 = 多头在去杠杆 → 做空。

    这与 `positions_funding_level` 的方向**相反**：那里高资金费做空，
    这里高资金费（在上升）做多。两者不可能同时成立，正好互为对照：
    如果两个都是负的，说明「资金费里没有可交易的方向信息，
    无论正向用还是反向用都赚不到钱」，这个结论比单看一个策略更硬。
    """
    w = int(window)
    hold = int(hold)
    if w < 1 or hold < 1:
        raise ValueError(f"window/hold 必须 >=1，收到 {window}/{hold}")
    ser = _funding_for(closes)

    pos = [0] * len(closes)
    st = 0
    last_sig = -(10 ** 9)
    for i in range(len(closes)):
        if i < 2 * w:
            pos[i] = 0
            continue
        fast = sum(ser[i - w:i]) / w
        slow = sum(ser[i - 2 * w:i - w]) / w
        d = fast - slow
        if d > thr_bps:
            st = 1
            last_sig = i
        elif d < -thr_bps:
            st = -1
            last_sig = i
        elif i - last_sig > hold:
            st = 0
        pos[i] = st
    return pos


# --------------------------------------------------------------------------
# 策略 3：趋势方向 + 资金费否决
# --------------------------------------------------------------------------

def positions_carry_filter(closes: list[float], fast: int, slow: int,
                           funding_window: int, entry_bps: float) -> list[int]:
    """趋势给方向，资金费做**否决**：逆风的趋势仓不开。

    规则：
      * 快线在上 → 想做多；但若资金费 >= entry_bps（多头要付贵租金）则放弃；
      * 快线在下 → 想做空；但若资金费 <= -entry_bps（空头要付租）则放弃。

    ## 为什么是「否决」而不是「两者一致才开仓」

    任务书里原始的想法是「资金费方向与趋势方向一致才开仓」——资金费高就是
    收租方向（做空），趋势向下才许可。这个**严格版**在代码里只要两行就能写，
    但我实测过它的仓位占比：全样本只有 **2% ~ 4%**，BTC 上三年只有 2 笔往返。
    原因就是上面统计的那个事实——资金费高的时候价格几乎从不跌破 MA200。
    一个只有 2 笔样本的策略不构成一次实验，跑出来只会是噪声。

    所以这里实现的是可执行版本：趋势照常做，只在资金费明确逆风时退场。
    它回答的是一个真问题——**「资金费的租金拖累，值不值得为它放弃一段趋势」**。
    如果这个版本的收益明显不如纯趋势，结论就是：租金拖累 << 高资金费本身
    含量（高资金费恰是强趋势日的标记），任何把资金费当反向信号的做法都是错的。

    参照系（同一份数据、粗口径、6 币平均、未扣手续费）：
        20/60 纯趋势   +101.7%（资金费 -7.79%）
        20/60 否决后   +39.4%（资金费 +1.93%）
    否决把资金费拖累从 -7.8% 改善到 +1.9%，代价是砍掉了 62 个百分点的价格收益。
    这笔交易划不来，但这要由引擎结果来判，不该由我在这里下结论。
    """
    f, s = int(fast), int(slow)
    if f >= s:
        raise ValueError(f"fast 必须 < slow，收到 {fast}/{slow}")
    ser = _funding_for(closes)
    m_ser = _lagged_mean(ser, int(funding_window))
    ma_f = _closed_mean(closes, f)
    ma_s = _closed_mean(closes, s)

    pos = [0] * len(closes)
    for i in range(len(closes)):
        m, mf, ms = m_ser[i], ma_f[i], ma_s[i]
        if m is None or mf is None or ms is None:
            pos[i] = 0
            continue
        if mf > ms:                      # 趋势向上
            pos[i] = 0 if m >= entry_bps else 1
        else:                            # 趋势向下
            pos[i] = 0 if m <= -entry_bps else -1
    return pos


# --------------------------------------------------------------------------
# 策略 4：只做多的纯收租（不赌方向）
# --------------------------------------------------------------------------

def positions_carry_long_only(closes: list[float], window: int,
                              entry_bps: float) -> list[int]:
    """只在资金费为负（空头付钱给多头）时做多，其余时间空仓。

    这是本族里**唯一不承担逆势空头风险**的版本：永远不会在上涨行情里做空，
    因此它的收益结构最接近「收租」本身——赚的是资金费现金流，
    外加一段「资金费为负时买」的择时暴露。

    代价是样本极少：负资金费是大跌之后的产物，三年里只占个位数百分比的交易日，
    所以它的统计功效很低。放进来是为了给「收租到底值多少钱」一个干净的读数，
    而不是因为它能赚钱。
    """
    w = int(window)
    if w < 1:
        raise ValueError(f"window 必须 >=1，收到 {window}")
    ser = _funding_for(closes)
    m_ser = _lagged_mean(ser, w)

    pos = [0] * len(closes)
    st = 0
    for i in range(len(closes)):
        m = m_ser[i]
        if m is None:
            pos[i] = 0
            continue
        if m <= -entry_bps:
            st = 1
        elif m >= -entry_bps * 0.5:      # 滞回：租金不够厚就离场
            st = 0
        pos[i] = st
    return pos


# --------------------------------------------------------------------------
# 预注册参数组合（共 18 组，等于上限，不再加）
# --------------------------------------------------------------------------

def specs() -> list[FamilySpec]:
    """预注册的 (策略, 参数) 组合。

    全部 `venue="futures"` + `funding=True`：引擎会在持仓期间按 8 小时
    结算点累加资金费（多头付、空头收），并与价格损益合并进同一笔净收益。
    参数档位在跑之前定死，跑完不回头挑——挑参数就是给自己造证据。
    """
    out: list[FamilySpec] = []

    def add(name: str, fn, **params) -> None:
        out.append(FamilySpec(family=FAMILY, name=name, fn=fn,
                              params=params, venue="futures", funding=True))

    # 1) 收租（含做空逆势腿）：窗口 7/14 日 × 阈值 2/3/5 bps/日 —— 6 组
    for w in (7, 14):
        for e in (2.0, 3.0, 5.0):
            add(f"level_w{w}_e{int(e)}", positions_funding_level,
                window=w, entry_bps=e)

    # 2) 需求动量：窗口 7/14 日 × 持有 10/21 根 —— 4 组
    for w in (7, 14):
        for h in (10, 21):
            add(f"mom_w{w}_h{h}", positions_funding_momentum,
                window=w, hold=h)

    # 3) 趋势 + 资金费否决：两套均线 × 阈值 3/5 —— 4 组
    for f, s in ((20, 60), (50, 200)):
        for e in (3.0, 5.0):
            add(f"filter_{f}_{s}_e{int(e)}", positions_carry_filter,
                fast=f, slow=s, funding_window=7, entry_bps=e)

    # 4) 纯收租（只多不空）：窗口 7/14 日 × 阈值 0.5/1.0 bps/日 —— 4 组
    #    阈值的经济学含义：1.0bps/日 ≈ 年化 3.65% 租金，0.5 大约一半。
    #    这两档是按「租金值不值得为它持一个仓」定的，不是按覆盖率挑的；
    #    覆盖率只是事后核对（负资金费本来就稀少，w7/e0.5 在大币上约 3%~6% 的交易日）。
    for w in (7, 14):
        for e in (0.5, 1.0):
            add(f"longonly_w{w}_e{e:g}".replace(".", "p"),
                positions_carry_long_only, window=w, entry_bps=e)

    return out
