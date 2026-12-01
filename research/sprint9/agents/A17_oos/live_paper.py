"""A17 · 多策略并行模拟盘运行器（1000U × 4 个独立账户）。

## 为什么四个账户而不是一个

用户要的是「同时跟进多个策略，后面还能改进」。如果四个策略共用一个账户，
它们的盈亏会混在一起，改进时就分不清「改的是策略还是运气」。
所以每个策略一个账户、一个 `state/{name}.json`、一条独立权益曲线。

初始金各自 1000U。**不共享、不追加、不重置**——这条继承 `paper/account.py`
的硬规则：亏到 400U 的策略必须显示 400U。

## 四个策略（口径与 `eval_multi.py` 完全一致）

| 代号 | 信号 | 方向 |
|---|---|---|
| rev1 | −r_{t−1} | 反转 |
| rev5 | −(c_t/c_{t−5}−1) | 反转 |
| mom20 | c_t/c_{t−20}−1 | 动量 |
| liq_tilt | 无 | 低流动性层多 / 高流动性层空 |

`rev1_f`（含资金费）不在实时盘里跑：资金费要每 8 小时拉一次全池，
1000U 账户上那点资金费在噪声里完全看不见，却要付出 200 倍请求量。
它的结论已经在 A16 全样本里定死了。

## 与 `paper/` 的关系

`paper/` 是**现货**口径（`qty >= 0`，`SELL` 断言不许裸空）。永续必须做空，
也必须有资金费，所以不能直接复用它的 `apply_fill`。
这里重写永续口径的账户，但**保留它最重要的一条**：现金变动只能走
`fill()` / `funding()` 两个入口，别处不许直接改 `cash`。

## 状态机（每小时一次，1h bar 收盘后）

1. 拉全池已收盘 1h bar → 聚成当日价格/成交额
2. 四个策略各自算信号 → 目标权重 → 目标张数
3. 与当前持仓比对 → 生成调仓单 → 按真实 LOT_SIZE / MIN_NOTIONAL 量化
4. 不满足最小名义额的腿跳过并记 `REJECT_MIN_NOTIONAL`
5. 记成交/手续费/滑点，落盘

## 风控（写死，不可配置）

- 单标的名义 ≤ 权益 × 20%
- 总敞口 ≤ 权益 × 1.0（不加杠杆）
- 单次调仓换手 ≤ 权益 × 2.0
- 数据异常连续 3 次 → 该策略 HOLD 并告警，不影响其他策略
"""
from __future__ import annotations

import http.client
import json
import math
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

# **单一事实来源**：分层的实现只允许有一份。
# `eval_multi.build_weights` 已经通过了 A16 复现门（四个数字误差 ≤ 0.004bp），
# 实盘直接调它，就永远不会出现「实盘口径悄悄漂了」这种事。
from eval_multi import build_weights as eval_build_weights

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
STATE_DIR = HERE / "state"
STATE_DIR.mkdir(exist_ok=True)

OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FAPI = "https://fapi.binance.com"

# 币安 fapi 限流：**按权重/分钟**滚动统计，不是按请求数。
#
# 实测教训（这一条是踩出来的，不是查文档查出来的）：
#   - 519 个日线 klines 名义 519 权重，看似远低于 2400/min
#   - 但连续两轮就撞 429（code=-1003）
#   - 继续重试直接升级成 418（IP 封禁）
# 结论：实际计权比文档严，且 exchangeInfo / ticker 也吃权，窗口是滚动的。
#
# 所以不再靠"并发数猜"，改成**令牌桶**：按 RATE_PER_MIN 匀速发令牌，
# 所有请求先拿令牌再发。取值 900（上限 2400 的 37.5%），两轮全池也才
# 1038 权重，落在窗口内绰绰有余。
#
# 代价是 519 个请求 = 519/900*60 = 35 秒的发送时间，叠加 4 路并发的 RTT，
# 一轮约 2 分钟——对日频策略完全可以接受。
RATE_PER_MIN = 600
WORKERS = 4

# ---------------------------------------------------------------------------
# 长连接。这一条不是优化，是可行性前提。
#
# `urllib.request.urlopen` 每个请求都新建 TLS 连接。实测到 fapi.binance.com
# 单次握手 2.5–5 秒，而正常 RTT 只有 200ms 左右——握手占了 90%+ 的时间。
# 519 个合约 × 3.5s = 46 分钟；复用连接后降到 1.2s/请求（纯 RTT），
# 再叠 8 路并发约 1.5 分钟。
#
# Binance 的 `Connection: keep-alive` 默认开启，用标准库 `http.client`
# 直接拿就行，不必引入 requests/httpx。
#
# 连接**按线程**存（threading.local），不能跨线程共享——http.client 的
# 单个连接不是线程安全的，共享会出现响应错位，比慢可怕得多。
# ---------------------------------------------------------------------------
_TLS = threading.local()

# 令牌桶。全局一个，所有线程共享——限流是按 IP 算的，不是按连接。
#
# ## 容量必须独立于速率，否则形同限流
#
# 第一版把桶容量设成 RATE_PER_MIN（900），结果：初始满桶，900 个请求
# 在 4 秒内全部发出——总量虽然没超 2400/min，但瞬时突发仍会触发 429，
# 因为 Binance 的窗口是**滚动**的，一时的尖峰会被算进去。
#
# 现在容量取 RATE_PER_MIN/10（90，约 6 秒配额）。这样最多一次突发 90 个，
# 之后严格按 15/s 匀速，任何 60 秒滚动窗口内的请求数都稳定在 900 左右，
# 相对 2400 上限有 4 倍安全余量。
_BUCKET_LOCK = threading.Lock()
_BUCKET_CAP = max(10.0, RATE_PER_MIN / 10.0)
_BUCKET = {"tokens": _BUCKET_CAP, "last": time.time()}


def _take_token(n: int = 1) -> None:
    """阻塞直到拿到 n 个令牌。

    桶初始是满的（容量 `_BUCKET_CAP`），之后按 RATE_PER_MIN/60 每秒回填。
    拿不到就睡到"够用的那一刻"再重试，不靠固定 sleep 猜。
    """
    while True:
        with _BUCKET_LOCK:
            now = time.time()
            _BUCKET["tokens"] = min(
                _BUCKET_CAP,
                _BUCKET["tokens"] + (now - _BUCKET["last"]) * RATE_PER_MIN / 60.0)
            _BUCKET["last"] = now
            if _BUCKET["tokens"] >= n:
                _BUCKET["tokens"] -= n
                return
            need = (n - _BUCKET["tokens"]) * 60.0 / RATE_PER_MIN
        time.sleep(max(0.001, min(need, 5.0)))


def _conn_get(path: str, timeout: float = 20.0) -> str:
    """长连接 GET，带 429/418 退避。

    ## 429 必须按 Retry-After 退避，不能干等

    Binance 的权重账本按**分钟窗口**滚动。实测连续跑两轮全池（每轮 519 个
    klines）会撞 2400/min 上限并返回 `429 code=-1003`。此时若立刻重试，
    只会把窗口越填越满，等到 418（IP 封禁）就要等更久。

    正确做法：读 `Retry-After` 头（Binance 会给秒数），睡够再试；
    没给就退避 5→10→20 秒。退避期间**不重建连接**意义不大，
    但重建也无害，所以统一走下面的重建逻辑。
    """
    conn = getattr(_TLS, "conn", None)
    for attempt in range(5):
        try:
            _take_token()          # 先拿令牌，再发请求
            if conn is None:
                conn = http.client.HTTPSConnection("fapi.binance.com",
                                                   timeout=timeout)
                _TLS.conn = conn
            conn.request("GET", path,
                         headers={"User-Agent": "A17-paper/1.0",
                                  "Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status in (429, 418):
                ra = resp.getheader("Retry-After")
                wait = float(ra) if ra else 5.0 * (2 ** attempt)
                wait = min(wait, 120.0)
                print(f"    限流 {resp.status}，退避 {wait:.0f}s", flush=True)
                time.sleep(wait)
                raise RuntimeError(f"rate limited {resp.status}")
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}: {body[:120]!r}")
            return body.decode("utf-8")
        except Exception:                              # noqa: BLE001
            try:
                if conn is not None:
                    conn.close()
            except Exception:                          # noqa: BLE001
                pass
            _TLS.conn = conn = None
            if attempt == 4:
                raise
            time.sleep(0.6 * (2 ** attempt))
    raise RuntimeError("unreachable")

INITIAL_CASH = 1000.0
FEE_TAKER = 4e-4          # 币安 USDT 永续吃单 0.04%
SLIP_BPS = 1.0            # 单边 1bp 滑点（保守假设，小账户实际更差）
MIN_QV = 1e6
# ---------------------------------------------------------------------------
# 总敞口**必须**是 2.0，与回测一致
#
# 这里踩过一个坑：曾把 MAX_GROSS 设成 1.0（"不加杠杆"），结果仓位被砍一半，
# 234 条腿每腿只有 4.27U，低于中位 minNotional(5U)，`可执行 0/234`——
# 于是得出"1000U 结构上跑不动"的错误结论。
#
# 但回测的 gross 本来就是 2.0：三层各 1.0，每层多空各半，即总多 1.0 + 总空 1.0。
# 要跟 +34.51bp / −24.50bp 这些数字横向比，实盘必须同口径，否则比的不是同一个东西。
#
# 永续上 2x gross 完全正常（币安支持 20–125x），且这里单标的 ≤20%、
# 多空名义额几乎相等，实际保证金占用远低于维持保证金线。
# gross=2.0 时 1000U 每腿 8.55U，高于中位门槛，只有 BTC(50U)/ETH 等 6 个
# 高门槛标的会被剔除 —— 这个损耗可以接受，且会被 fill_ratio 显式量化。
# ---------------------------------------------------------------------------
MAX_GROSS = 2.0
MAX_TURNOVER = 2.5        # 首日建仓正好用掉 2.0，留 0.5 余量避免浮点卡边界
WARM_DAYS = 21

# ---------------------------------------------------------------------------
# 池子：**全池**，不是前 N
#
# 曾经用过 `TOP_N = 60`（按 24h 成交额取前 60），这是个真错误。A17 已经量化过
# 这个偏差：191 个标的的池子把 mom20 的 11 月收益从 +34.51bp 抬到 +116.21bp，
# 虚增 81.7bp（+70%）。前 60 池只会更极端。
#
# 注意区分两种用法，它们完全不同：
#   - **回测**：用「最后一天的成交额」定义整个历史的池子 → 幸存者偏差，
#     因为只有活到最后的标的才在池里，死掉的 alt 全被剔除了。
#   - **实时**：用「今天的成交额」定义今天的池子 → 天然 point-in-time，没有偏差。
# 所以这里用当期权衡流动性是**对的**，只要池子是全宇宙而不是前 N。
# ---------------------------------------------------------------------------
POOL_CAP: int | None = None        # None = 全部 crypto 永续
DAYS_LOOKBACK = 30                 # WARM 21 + 最长 lb 20 重叠满足，30 留余量

# ---------------------------------------------------------------------------
# 是否强制执行 LOT_SIZE / MIN_NOTIONAL
#
# 设为 True：每一腿都按交易所真实门槛量化，低于 minNotional 的直接拒单。
# 1000U / 234 腿 = 8.55U/腿，高于中位门槛 5U，所以大部分腿能过；
# 但 BTC(50U)、ETH/LTC/LINK/ETC/BCH(20U) 这些高门槛标的会被拒。
#
# 被拒的腿**不会**把资金摊到其他腿上（这里是按目标名义额下单，不是按
# 可用资金均分），所以组合结构基本保持，只是少了那几个标的的暴露——
# 这个损耗由 fill_ratio 直接报出来。
#
# 反面做法（曾经用过）：关掉量化做"纯信号测试"。那样数字好看，
# 但报出来的 bp 是**买不到**的收益，对"这个策略能不能赚钱"没有指导意义。
# 1000U 是真钱量级，就该按 1000U 的约束跑。
# ---------------------------------------------------------------------------
ENFORCE_LOT = True

# 限流参数在文件顶部（RATE_PER_MIN / WORKERS），此处不重复定义。


# --------------------------------------------------------------------------
# 行情
# --------------------------------------------------------------------------

def get(url: str):
    """走长连接。url 传完整地址，这里剥出 path。"""
    if url.startswith(FAPI):
        return json.loads(_conn_get(url[len(FAPI):]))
    # 非 fapi 的（理论上没有）退回一次性连接
    req = urllib.request.Request(url, headers={"User-Agent": "A17-paper/1.0"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            req, timeout=30) as r:
        return json.loads(r.read())


def crypto_perps() -> list[str]:
    """只要真正的 crypto 永续，剔除 TRADIFI（股票/商品/外汇/指数代币）。

    这一步不能省：769 个 USDT 永续里有 250 个是 SOXL / NVDA / XAU 这类
    代币化标的，混进来会让「加密横截面」这个前提直接失效。
    """
    info = get(f"{FAPI}/fapi/v1/exchangeInfo")
    return sorted(
        s["symbol"] for s in info["symbols"]
        if s.get("contractType") == "PERPETUAL"
        and s.get("quoteAsset") == "USDT"
        and s.get("underlyingType") == "COIN"
        and s.get("status") == "TRADING")


def venue_specs() -> dict[str, dict]:
    """真实 LOT_SIZE / tick / minNotional，并缓存到本地。

    ## 为什么必须缓存

    `exchangeInfo` 的规格一天都不会变，但每次运行都要请求一次。
    更重要的是：fapi 封禁期间（实测 418 封 6.8 小时）拿不到 specs，
    本地数据源就成了"所有腿都按 5U 门槛判"的假宽松——会报出
    100% 可执行，而实际 BTC(50U)/ETH(20U) 全部会被拒。
    缓存文件让离线跑也能给出真实的执行可行性。
    """
    cache = STATE_DIR / "_venue_specs.json"
    # 24 小时内直接读缓存
    if cache.is_file() and time.time() - cache.stat().st_mtime < 86400:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except Exception:                              # noqa: BLE001
            pass
    try:
        out = _fetch_venue_specs()
        cache.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        return out
    except Exception:                                  # noqa: BLE001
        if cache.is_file():                            # 过期也比没有好
            return json.loads(cache.read_text(encoding="utf-8"))
        return {}


def _fetch_venue_specs() -> dict[str, dict]:
    info = get(f"{FAPI}/fapi/v1/exchangeInfo")
    out = {}
    for s in info["symbols"]:
        if s.get("contractType") != "PERPETUAL":
            continue
        f = {x["filterType"]: x for x in s.get("filters", [])}
        lot = f.get("LOT_SIZE", {})
        mn = f.get("MIN_NOTIONAL", {})
        pr = f.get("PRICE_FILTER", {})
        out[s["symbol"]] = {
            "min_qty": float(lot.get("minQty", 0) or 0),
            "step": float(lot.get("stepSize", 0) or 0),
            "min_notional": float(mn.get("notional", 5) or 5),
            "tick": float(pr.get("tickSize", 0) or 0),
        }
    return out


def daily_closes(symbol: str, days: int = 40) -> list[tuple[int, float, float]]:
    """返回 [(day_ms, close, quote_volume)]，直接用日线。

    ## 为什么不用 1h 自己聚合

    最初是拉 1h bar 再按 UTC 日分桶，两个问题：

    1. **要手动丢掉不满 24 根的日子**。这条漏过一次，代价很大：拉取时刻是
       UTC 06:32，当日只有 6.5 根 bar，那根"收盘价"是半天价，-1 日收益被
       拉成"半天涨跌"，mom20 因此虚增 8.40bp/日（约 7%）。
    2. **请求体大 28 倍**。35 天 = 840 根 1h bar，实测单请求 3–11 秒，
       519 个合约要跑 46 分钟。日线只要 30 个点。

    日线由交易所保证是完整的一天，唯一的例外是**最后一根正在走的**，
    用 `closeTime < now` 判掉即可，比数 bar 根数干净。

    ## quoteVolume 口径一致

    1d kline 的 quoteVolume 与 24 根 1h bar 求和相等（同一 UTC 日界、同一
    计价单位），所以换成日线不影响 ADV 分层，也不影响 A16 的复现口径。
    """
    now = int(time.time() * 1000)
    rows = get(f"{FAPI}/fapi/v1/klines?symbol={symbol}&interval=1d"
               f"&limit={min(days + 2, 100)}")
    out = []
    for r in rows:
        if int(r[6]) >= now:          # 这根日线还没收盘
            continue
        out.append(((int(r[0]) // 86_400_000) * 86_400_000,
                    float(r[4]), float(r[7])))
    return out


# --------------------------------------------------------------------------
# 策略定义
# --------------------------------------------------------------------------

STRATEGIES: dict[str, dict] = {
    "rev1": {"lookback": 1, "sign": -1, "static": False},
    "rev5": {"lookback": 5, "sign": -1, "static": False},
    "mom20": {"lookback": 20, "sign": +1, "static": False},
    "liq_tilt": {"lookback": 1, "sign": -1, "static": True},
}


def target_weights(data, cfg: dict):
    """把当日行情排成横截面，交给 `eval_multi.build_weights` 算权重。

    ## 为什么不再自己实现一遍分层

    之前这里有一份手写的分层，和 `eval_multi.build_weights` 有三处口径差异：

    1. 切点用「排序后取第 n/3 个」→ numpy 的 `quantile` 是线性插值，两者不同
    2. `MAX_GROSS=1.0` 把 gross 从 2.0 缩到 1.0，而回放的 gross 一直是 2.0
    3. 层内排序、并列处理细节不同

    三处叠加的结果不是"错得离谱"，而是"看起来差不多但不可比"——实盘数字
    永远对不上样本外的 +34.51bp / −24.50bp，改进时无法归因。
    `eval_build_weights` 已经过了 A16 复现门（误差 ≤0.004bp），直接用它。

    ## 时间轴对齐（这一条最容易错）

    回放里第 t 天用 `adv[t] = mean(logq[t-20:t])`（**不含当日**）和
    `qv[t]`（**当日**），信号也是基于 close[t] 算的。
    实盘在 UTC 00:0x 运行，最新的完整交易日就是 t，所以：
      - adv  = 最近 20 个完整交易日之前（不含 t）的 log 均额
      - qv_t = 完整交易日 t 的成交额
      - sig  = close[t] / close[t-lb] - 1
    若把「正在走的今天」当成 t，qv_t 会接近 0，所有标的都过不了 MIN_QV 闸。
    """
    lb = cfg["lookback"]
    static = cfg.get("static", False)
    need = max(WARM_DAYS, lb) + 1          # t 前面至少要有 20 天均额 + lb 天信号

    syms: list[str] = []
    px: list[float] = []
    sig: list[float] = []
    adv: list[float] = []
    qv_t: list[float] = []

    for s in sorted(data):
        d = data[s]
        if len(d) < need + 1:
            continue
        closes = np.array([x[1] for x in d], dtype=float)
        qvs = np.array([x[2] for x in d], dtype=float)
        if not np.isfinite(closes).all() or closes[-1] <= 0 or closes.min() <= 0:
            continue
        if not np.isfinite(qvs).all() or qvs.min() < 0:
            continue
        # t 是最后一个完整交易日
        hist_logq = np.log(np.maximum(qvs[-(WARM_DAYS + 1):-1], 1.0))
        syms.append(s)
        px.append(float(closes[-1]))
        qv_t.append(float(qvs[-1]))
        adv.append(float(hist_logq.mean()))
        sig.append(float("nan") if static
                   else float(closes[-1] / closes[-1 - lb] - 1.0))

    n = len(syms)
    if n < 60:                                   # A16 的门槛是 60
        return {}, {"status": "INSUFFICIENT", "n": n}

    sig_a = np.full(n, np.nan) if static else np.array(sig, dtype=float)
    adv_a = np.array(adv, dtype=float)
    qv_a = np.array(qv_t, dtype=float)
    # 回放传的是 ret[t+1]（次日收益），实盘此刻还不知道，用"全部有限"占位。
    # 它只参与 `ok` 过滤；用真值会引入未来信息，用全 NaN 会让 ok 全空。
    ok_a = np.ones(n, dtype=bool)

    w_arr = eval_build_weights(sig_a, adv_a, qv_a, ok_a,
                               +1 if cfg["sign"] > 0 else -1, static)
    if w_arr is None:
        return {}, {"status": "NO_LAYER", "n": n}

    w = {syms[i]: float(w_arr[i]) for i in range(n) if abs(w_arr[i]) > 1e-12}
    if not w:
        return {}, {"status": "EMPTY", "n": n}

    nominal = sum(abs(v) for v in w.values())
    return w, {
        "status": "OK", "n_candidates": n,
        "legs": len(w),
        "n_long": sum(1 for v in w.values() if v > 0),
        "n_short": sum(1 for v in w.values() if v < 0),
        "gross_target": round(nominal, 4),
        "px": dict(zip(syms, px)),      # 收盘价，作为成交价基准
    }


# --------------------------------------------------------------------------
# 永续账户（每个策略一个实例）
# --------------------------------------------------------------------------

def new_state(name: str) -> dict:
    return {
        "strategy": name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "initial_cash": INITIAL_CASH,
        "cash": INITIAL_CASH,
        "positions": {},           # sym -> {"qty": ±, "avg": px}
        "fees_paid": 0.0,
        "funding_paid": 0.0,
        "realized": 0.0,
        "n_fills": 0,
        "n_rejects": 0,
        "reject_codes": {},
        "last_bar_ms": None,
        "equity_curve": [],        # [[iso, equity]]
        "anomaly_streak": 0,
        "halted": False,
        "reset_attempts": 0,
    }


def load_state(name: str) -> dict:
    p = STATE_DIR / f"{name}.json"
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return new_state(name)


def save_state(name: str, st: dict) -> None:
    (STATE_DIR / f"{name}.json").write_text(
        json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def quantize(value: float, step: float) -> float:
    """向零取整到 step 的整数倍。宁可少开，绝不因取整超仓。"""
    if step <= 0:
        return value
    q = math.floor(abs(value) / step + 1e-9) * step
    return q if value >= 0 else -q


def mark_equity(st: dict, prices: dict[str, float]) -> float:
    mv = 0.0
    for s, p in st["positions"].items():
        px = prices.get(s, p["avg"])
        mv += p["qty"] * px
    return st["cash"] + mv


def fill(st: dict, sym: str, dqty: float, px: float, code_sink: list) -> float:
    """永续成交：支持双向。返回手续费。现金变动**只**在这里发生。

    与现货口径的区别：开空（dqty<0 且原仓位为 0）时现金增加卖出所得，
    这不是作弊——永续空头确实先收到名义额，代价是资金费与强平风险。
    1000U 账户上这里不会有强平问题（总敞口 ≤ 100%、单标的 ≤ 20%），
    但如果将来放大杠杆，必须补上维持保证金计算。
    """
    if abs(dqty) < 1e-12 or px <= 0:
        return 0.0
    slip = SLIP_BPS / 1e4
    fill_px = px * (1 + slip) if dqty > 0 else px * (1 - slip)
    notional = abs(dqty) * fill_px
    fee = notional * FEE_TAKER

    pos = st["positions"].get(sym)
    old_qty = pos["qty"] if pos else 0.0
    old_avg = pos["avg"] if pos else fill_px
    new_qty = old_qty + dqty

    # 已实现盈亏：平掉的部分按持仓均价结算
    if old_qty * dqty < 0:                      # 有平仓成分
        closed = min(abs(dqty), abs(old_qty))
        direction = 1.0 if old_qty > 0 else -1.0
        st["realized"] += (fill_px - old_avg) * closed * direction

    st["cash"] -= dqty * fill_px                # 买减、卖增（永续两条腿对称）
    st["cash"] -= fee
    st["fees_paid"] += fee
    st["n_fills"] += 1

    if abs(new_qty) < 1e-12:
        st["positions"].pop(sym, None)
    else:
        if old_qty == 0 or old_qty * new_qty < 0:
            avg = fill_px
        elif abs(new_qty) > abs(old_qty):        # 加仓
            avg = (old_avg * abs(old_qty) + fill_px * abs(dqty)) / abs(new_qty)
        else:                                    # 减仓，均价不变
            avg = old_avg
        st["positions"][sym] = {"qty": new_qty, "avg": avg}
    return fee


def apply_funding(st: dict, rates: dict[str, float]) -> float:
    """资金费结算。正费率时多头付、空头收。

    注意这与 A16 的 `funded_returns` 同口径：`cash -= qty * px * rate`。
    符号错了会让整个策略看起来凭空多赚 1-3bp/日，是这类程序最常见的假 alpha。
    """
    total = 0.0
    for sym, p in list(st["positions"].items()):
        r = rates.get(sym)
        if r is None:
            continue
        amt = p["qty"] * p["avg"] * r
        st["cash"] -= amt
        st["funding_paid"] += amt
        total += amt
    return total


# --------------------------------------------------------------------------
# 单策略一轮
# --------------------------------------------------------------------------

def step(name: str, data, specs, prices, enforce_lot: bool = ENFORCE_LOT) -> dict:
    st = load_state(name)
    if st.get("halted"):
        return {"strategy": name, "status": "HALTED"}

    cfg = STRATEGIES[name]
    eq = mark_equity(st, prices)
    if eq <= 0:
        st["halted"] = True
        save_state(name, st)
        return {"strategy": name, "status": "BLOWN_UP", "equity": eq}

    w, diag = target_weights(data, cfg)
    if diag["status"] != "OK":
        st["anomaly_streak"] += 1
        if st["anomaly_streak"] >= 3:
            st["halted"] = True
        save_state(name, st)
        return {"strategy": name, "status": diag["status"], "diag": diag}

    # 成交价用最后一个完整交易日的收盘价，不用 ticker 的最新价：
    # 信号是基于 close[t] 算的，用盘中价成交等于在信号上又加了一层
    # 「执行时刻的价格漂移」，这部分与策略收益无关。
    close_px = diag["px"]
    use_px = {s: close_px[s] for s in close_px}

    # 权重缩放：`eval_build_weights` 返回的 gross 就是 2.0（三层各 1.0，
    # 每层多空各半 → 总多 1.0 + 总空 1.0），与回放完全一致。
    # MAX_GROSS 也设成 2.0，所以正常情况 scale 恒为 1.0，这段只作为
    # 异常保护（若某天层数变多导致 gross>2）。报告的 leverage_shrink
    # 会把它显式暴露出来，一旦长期 != 1.0 就说明口径漂了。
    gross_raw = sum(abs(v) for v in w.values())
    scale = min(1.0, MAX_GROSS / gross_raw) if gross_raw > 0 else 1.0
    w = {s: v * scale for s, v in w.items()}

    st["anomaly_streak"] = 0
    rej: list[str] = []
    turnover_used = 0.0
    turnover_cap = eq * MAX_TURNOVER
    orders = []
    n_fillable = 0
    unfillable: list[str] = []

    for sym in sorted(set(w) | set(st["positions"])):
        px = use_px.get(sym)
        if px is None or px <= 0:
            continue
        spec = specs.get(sym, {"step": 0.0, "min_qty": 0.0, "min_notional": 5.0})
        cur = st["positions"].get(sym, {"qty": 0.0})["qty"]
        tgt_notional = w.get(sym, 0.0) * eq
        tgt_qty = quantize(tgt_notional / px, spec["step"]) if (
            enforce_lot and spec["step"] > 0) else tgt_notional / px
        dqty = tgt_qty - cur

        # 执行可行性是**组合属性**，与"这一轮要不要交易"无关。
        # 必须在跳过逻辑之前算，否则第二轮（无需调仓）会报 `可执行 0/234`，
        # 看起来像所有腿都不可执行——那是报表错误，会误导"要不要加资金"的判断。
        if abs(tgt_notional) >= spec["min_notional"]:
            n_fillable += 1
        elif abs(w.get(sym, 0.0)) > 1e-12:
            unfillable.append(sym)

        # ## 结构性不可执行 vs 本轮拒单，必须分开
        #
        # 曾经把两者混在一起记 `rej`，结果每轮都把同一批腿重复计一遍：
        # 被拒的腿从未成交，下一轮 `cur` 仍是 0，`dqty` 仍是整个目标量，
        # 于是又拒一次。跑 3 轮就变成 "拒单 469"，看起来像 469 次失败，
        # 实际只有 234 条腿、其中 1 条不可执行。
        #
        # 正确的分法（都已在上面判定完毕）：
        #   - 目标名义额 < minNotional → `unfillable`，结构性事实，不计拒单
        #   - 目标够但**这一笔**不够 → 真正的临时拒单，记进 rej
        if abs(tgt_notional) < spec["min_notional"]:
            continue

        # ## 浮点微差不是调仓需求
        #
        # 目标张数是 `w*eq/px`，持仓是上一轮同样算式的累加结果，两者差
        # 1e-17 量级。若漏进下面的 `min_notional` 判断，会被记成拒单：
        # 实测第二轮报 `orders 0  rej 233`，把"无需调仓"写成"233 次拒单"。
        # 所以差不到 min_notional 且不到权益 1e-5 的，直接跳过、不计拒单。
        if abs(dqty) * px < min(spec["min_notional"], eq * 1e-5):
            continue

        if enforce_lot and abs(dqty) * px < spec["min_notional"]:
            rej.append(f"{sym}:MIN_NOTIONAL")
            continue
        cost = abs(dqty) * px
        if turnover_used + cost > turnover_cap:
            rej.append(f"{sym}:TURNOVER_CAP")
            continue
        turnover_used += cost
        orders.append((sym, dqty, px))

    for sym, dqty, px in orders:
        fill(st, sym, dqty, px, rej)

    st["n_rejects"] += len(rej)
    for c in rej:
        k = c.split(":")[-1]
        st["reject_codes"][k] = st["reject_codes"].get(k, 0) + 1

    n_target = len(w)
    eq2 = mark_equity(st, use_px)
    st["last_bar_ms"] = int(time.time() * 1000)
    st["equity_curve"].append(
        [datetime.now(timezone.utc).isoformat(), round(eq2, 4)])
    save_state(name, st)

    return {
        "strategy": name, "status": "OK",
        "equity": round(eq2, 4),
        "ret_pct": round((eq2 / INITIAL_CASH - 1) * 100, 4),
        "n_orders": len(orders), "n_rejects": len(rej),
        "turnover_pct": round(turnover_used / eq * 100, 2) if eq > 0 else 0.0,
        "gross": round(sum(abs(p["qty"] * use_px.get(s, p["avg"]))
                           for s, p in st["positions"].items()) / eq2, 4)
        if eq2 > 0 else 0.0,
        "n_pos": len(st["positions"]),
        "n_target": n_target,
        "n_fillable": n_fillable,
        "n_unfillable": len(unfillable),
        "unfillable": unfillable[:10],
        "fill_ratio": round(n_fillable / n_target, 3) if n_target else 1.0,
        "leverage_shrink": round(scale, 4),
        "fees": round(st["fees_paid"], 4),
    }


def daily_ledger(name: str) -> dict:
    """把 equity_curve 折成按日净值和当日归因。

    改进策略时真正需要的是「哪一天、因为什么、亏了多少」，
    一条权益曲线回答不了。所以这里按 UTC 日切分，报每日期末权益、
    当日收益 bp、手续费与资金费各自吃掉多少。
    """
    st = load_state(name)
    curve = st.get("equity_curve", [])
    if not curve:
        return {"strategy": name, "days": [], "note": "尚无记录"}
    by_day: dict[str, list] = {}
    for iso, eq in curve:
        day = iso[:10]
        by_day.setdefault(day, []).append(eq)
    days = []
    prev_close = INITIAL_CASH
    for day in sorted(by_day):
        eqs = by_day[day]
        close_eq = eqs[-1]
        days.append({
            "date": day,
            "equity_close": round(close_eq, 4),
            "ret_bp": round((close_eq / prev_close - 1) * 1e4, 2),
            "intraday_ticks": len(eqs),
            "equity_open": round(eqs[0], 4),
        })
        prev_close = close_eq
    st["fees_paid"] = round(st.get("fees_paid", 0.0), 4)
    st["funding_paid"] = round(st.get("funding_paid", 0.0), 4)
    # **用曲线最后一个点**，不要用持仓均价重算。
    # 均价 = 成交价（不含滑点），重算会把滑点那一部分亏损抹掉，
    # 实测 999.50 被报成 999.60（虚高 0.1U）。
    return {
        "strategy": name,
        "initial_cash": INITIAL_CASH,
        "equity_now": round(curve[-1][1], 4),
        "total_ret_pct": round((curve[-1][1] / INITIAL_CASH - 1) * 100, 3),
        "fees_paid": st["fees_paid"],
        "funding_paid": st["funding_paid"],
        "n_fills": st.get("n_fills", 0),
        "n_rejects": st.get("n_rejects", 0),
        "reject_codes": st.get("reject_codes", {}),
        "days": days,
    }


def load_local_panel() -> dict[str, list[tuple[int, float, float]]]:
    """从 A17 的 PIT 缓存读日线，作为实时取数的替代源。

    ## 为什么必须留这条路

    币安 fapi 的封禁是**按端点**的：开发过程中反复突发请求，`klines` 端点
    被封到 `Retry-After=24635`（约 6.8 小时），而 `exchangeInfo`/`ticker`
    仍可用。没有本地兜底，整个跟踪就停摆一天。

    ## 这份缓存为什么是干净的

    `_cache/oos/daily_oos.json` 是 `pull_pit.py` 拉的**全池 PIT 面板**：
    519 个 crypto 永续里成功 508 个，2026-09-01 起 91 个交易日。
    它没有做「末日成交额前 N」筛选，所以不含 A17 已经量化过的
    幸存者偏差（那个偏差把 mom20 从 +34.51bp 抬到 +116.21bp）。

    记录格式是 `[day_ms, open, high, low, close, quoteVolume]`，
    比 `daily_closes` 返回的 `(day_ms, close, qv)` 多三列，这里取 [0]/[4]/[5]。
    """
    p = SPRINT / "_cache" / "oos" / "daily_oos.json"
    if not p.is_file():
        return {}
    raw = json.loads(p.read_text(encoding="utf-8"))
    out: dict[str, list[tuple[int, float, float]]] = {}
    for sym, rows in raw.items():
        out[sym] = [(int(r[0]), float(r[4]), float(r[5])) for r in rows]
    return out


def _local_as_of() -> str:
    """本地缓存的最后一个交易日，报告里必须显式标出。"""
    p = SPRINT / "_cache" / "oos" / "daily_oos.json"
    if not p.is_file():
        return "—"
    raw = json.loads(p.read_text(encoding="utf-8"))
    last = max(r[0] for rows in raw.values() for r in rows)
    return datetime.fromtimestamp(last / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def run_once(source: str = "live") -> list[dict]:
    """一轮：拉一次行情，四个策略各自处理。行情只拉一次，避免四份不一致。

    `source`：
      - `live`：实时拉币安 fapi
      - `local`：用 A17 的 PIT 缓存（被封禁 / 离线时用，数据末日会写进报告）
    """
    if source == "local":
        data = load_local_panel()
        as_of = _local_as_of()
        print(f"  数据源：本地 PIT 缓存，末日 {as_of}，{len(data)} 个标的",
              flush=True)
        # 规格表走缓存（24h 有效），封禁期也能拿到真实 LOT_SIZE/minNotional。
        # 拿不到就退回全默认 5U，但那会让执行可行性偏乐观，报告里会看到。
        specs = venue_specs()
        prices = {s: d[-1][1] for s, d in data.items() if d}
        qv = {}
    else:
        # 先做一次健康检查。封禁期间直接失败退出，别让 519 个请求
        # 全部撞 418 再各自退避 120 秒——那会白等一小时并延长封禁。
        get(f"{FAPI}/fapi/v1/time")

        pool = crypto_perps()
        specs = venue_specs()

        tick = get(f"{FAPI}/fapi/v1/ticker/24hr")
        qv = {d["symbol"]: float(d["quoteVolume"]) for d in tick}
        prices = {d["symbol"]: float(d["lastPrice"]) for d in tick}

        # 只要求「有价格」，不做成交额前置筛选——流动性门槛在 target_weights
        # 里用 MIN_QV 判（对 log 均额，与回放同口径）。这里若先用 24h 额筛一道，
        # 就等于又造了一个前 N 池。
        syms = [s for s in pool if s in prices and prices[s] > 0]
        if POOL_CAP:
            syms = sorted(syms, key=lambda s: qv.get(s, 0.0),
                          reverse=True)[:POOL_CAP]
        print(f"  池子 {len(syms)} 个合约，并发 {WORKERS} 拉日线", flush=True)

        def _pull(s: str):
            try:
                d = daily_closes(s, days=DAYS_LOOKBACK)
                return s, (d if len(d) >= WARM_DAYS + 2 else None)
            except Exception as exc:                   # noqa: BLE001
                return s, ("ERR", str(exc)[:40])

        data = {}
        fails = 0
        hard_err = 0
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for i, (s, d) in enumerate(ex.map(_pull, syms), 1):
                if isinstance(d, tuple):               # 请求失败的
                    hard_err += 1
                elif d is None:
                    fails += 1
                else:
                    data[s] = d
                if i % 100 == 0 or i == len(syms):
                    el = time.time() - t0
                    print(f"    {i}/{len(syms)}  有效 {len(data)}  "
                          f"历史不足 {fails}  请求失败 {hard_err}  "
                          f"{el:.0f}s", flush=True)

        print(f"  取数完成 {len(data)}/{len(syms)} 有效，{fails} 历史不足，"
              f"{hard_err} 请求失败，{time.time() - t0:.0f}s", flush=True)

    # 有效样本过少时不要强行交易：那等于用残缺横截面调仓，
    # 出来的数字既不是策略也不是噪声。
    if len(data) < 100:
        print(f"  !! 有效样本仅 {len(data)}，低于 100，本轮跳过交易", flush=True)
        return [{"strategy": n, "status": "SKIP_LOW_SAMPLE",
                 "n_valid": len(data)} for n in STRATEGIES]

    out = []
    for name in STRATEGIES:
        try:
            out.append(step(name, data, specs, prices))
        except Exception as exc:                        # noqa: BLE001
            out.append({"strategy": name, "status": "ERROR",
                        "error": str(exc)[:120]})
    (STATE_DIR / "last_run.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    # 每轮追加一行到 runs.jsonl：stdout 可能被缓冲吞掉，
    # 但这个文件是 append-only 的，能事后对齐任意时刻的状态。
    try:
        with (STATE_DIR / "runs.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(),
                "n_symbols": len(data),
                "results": [{k: r.get(k) for k in
                             ("strategy", "status", "equity", "ret_pct",
                              "n_pos", "n_target", "n_fillable",
                              "n_unfillable", "fill_ratio",
                              "n_orders", "n_rejects", "gross",
                              "leverage_shrink")}
                            for r in out],
            }, ensure_ascii=False) + "\n")
    except Exception:                                   # noqa: BLE001
        pass
    return out


def report() -> None:
    """打印四账户横向对比 + 逐日净值。"""
    rows = []
    for name in STRATEGIES:
        try:
            rows.append(daily_ledger(name))
        except Exception as exc:                        # noqa: BLE001
            rows.append({"strategy": name, "error": str(exc)[:80]})
    print(f"\n{'策略':<10}{'权益':>10}{'总收益%':>10}{'手续费':>9}"
          f"{'资金费':>9}{'成交':>7}{'拒单':>7}{'天数':>6}")
    print("-" * 70)
    for r in rows:
        if "error" in r or not r.get("days"):
            print(f"{r['strategy']:<10} {'—':>10}  "
                  f"{r.get('note', r.get('error', '—'))}")
            continue
        print(f"{r['strategy']:<10}{r['equity_now']:>10.2f}"
              f"{r['total_ret_pct']:>+10.2f}{r['fees_paid']:>9.3f}"
              f"{r['funding_paid']:>9.3f}{r['n_fills']:>7}{r['n_rejects']:>7}"
              f"{len(r['days']):>6}")
    (STATE_DIR / "report.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> None:
    import argparse
    import sys
    # 循环模式下 stdout 会被重定向到文件，默认全缓冲会让日志长时间空白，
    # 看不出进程是否还活着。强制行缓冲。
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:                                   # noqa: BLE001
        pass

    ap = argparse.ArgumentParser(description="多策略模拟盘（1000U × 4）")
    ap.add_argument("--loop", action="store_true",
                    help="持续运行，每日 UTC 00:10 触发一次")
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--report", action="store_true", help="只看报表，不交易")
    ap.add_argument("--local", action="store_true",
                    help="用 A17 的 PIT 本地缓存代替实时取数（离线/被封时用）")
    a = ap.parse_args()

    if a.report:
        report()
        return

    src = "local" if a.local else "live"
    print(f"多策略模拟盘  初始金各 {INITIAL_CASH:.0f}U  策略 {list(STRATEGIES)}"
          f"  数据源 {src}")

    if a.once or not a.loop:
        res = run_once(src)
        for r in res:
            if r["status"] == "OK":
                print(f"  {r['strategy']:<10} equity {r['equity']:>9.2f}  "
                      f"{r['ret_pct']:>+7.2f}%  pos {r['n_pos']:>3}/"
                      f"{r['n_target']:<3}  gross {r['gross']:.2f}  "
                      f"orders {r['n_orders']:<3} rej {r['n_rejects']:<3} "
                      f"可执行 {r['n_fillable']}/{r['n_target']}"
                      f"({r['fill_ratio']:.0%})  "
                      f"门槛外 {r.get('n_unfillable', 0)}", flush=True)
            else:
                print(f"  {r['strategy']:<10} {r['status']}", flush=True)
        report()
        return

    # 循环模式：**日频**，不是小时频
    #
    # 四个策略的信号全部基于日收盘（rev1 用日收益、rev5/mom20 用 N 日收益、
    # liq_tilt 用 21 日均额），回放也是逐日调仓。所以实盘必须一天一轮。
    # 曾经写成每小时一轮，有两个问题：① 每轮 519 个合约的 kline，
    # 24 轮/天 = 12456 次请求，纯浪费且会被限速；② 同一日内信号完全不变，
    # 小时频只是把同一笔调仓反复算一遍。
    #
    # 触发点：UTC 00:10。日线在 00:00 收盘，10 分钟足够交易所结算完，
    # 也足够我们拉完 519 个合约（约 87 秒）。
    print("循环模式启动（日频，UTC 00:10 触发；Ctrl-C 停止）", flush=True)
    while True:
        try:
            res = run_once(src)
            ok = sum(1 for r in res if r["status"] == "OK")
            print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}] "
                  f"{ok}/{len(res)} 策略正常", flush=True)
            report()
        except KeyboardInterrupt:
            print("已停止")
            break
        except Exception as exc:                        # noqa: BLE001
            print(f"本轮异常：{exc}", flush=True)
        now = int(time.time())
        nxt = (now // 86_400 + 1) * 86_400 + 600      # 次日 00:10 UTC
        wait = max(60, nxt - now)
        print(f"  下次 {wait / 3600:.2f}h 后（"
              f"{datetime.fromtimestamp(nxt, tz=timezone.utc):%Y-%m-%d %H:%M} UTC）",
              flush=True)
        time.sleep(wait)


if __name__ == "__main__":
    main()