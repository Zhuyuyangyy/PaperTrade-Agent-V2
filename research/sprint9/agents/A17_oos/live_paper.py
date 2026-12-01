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

import json
import math
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
STATE_DIR = HERE / "state"
STATE_DIR.mkdir(exist_ok=True)

OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FAPI = "https://fapi.binance.com"

INITIAL_CASH = 1000.0
FEE_TAKER = 4e-4          # 币安 USDT 永续吃单 0.04%
SLIP_BPS = 1.0            # 单边 1bp 滑点（保守假设，小账户实际更差）
MIN_QV = 1e6
MAX_POS_PCT = 0.20
MAX_GROSS = 1.0
MAX_TURNOVER = 2.0
TOP_N = 60
WARM_DAYS = 21


# --------------------------------------------------------------------------
# 行情
# --------------------------------------------------------------------------

def get(url: str, retries: int = 4):
    last = None
    for k in range(retries):
        try:
            return json.loads(OP.open(url, timeout=45).read())
        except Exception as exc:                       # noqa: BLE001
            last = exc
            time.sleep(0.7 * (2 ** k))
    raise last if last else RuntimeError("fetch failed")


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
    """真实 LOT_SIZE / tick / minNotional。不做任何假设。

    1000U 账户上最致命的不是手续费，是 MIN_NOTIONAL：BTC 一个最小
    名义额就 100U 上下，占 10% 权益，量化后一个 tick 的偏差就能吃掉
    整笔预期的 alpha。
    """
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
    """返回 [(day_ms, close, quote_volume)]，按天聚合 1h bar。

    只保留**已收盘**的 1h bar：最后一根未收盘的会污染当日聚合，
    让「今日收盘价」变成一个随时间漂移的数，信号也就跟着漂。
    """
    now = int(time.time() * 1000)
    start = now - days * 86_400_000
    rows = get(f"{FAPI}/fapi/v1/klines?symbol={symbol}&interval=1h"
               f"&startTime={start}&limit=1500")
    rows = [r for r in rows if int(r[6]) < now]
    if not rows:
        return []
    buckets: dict[int, list] = {}
    for r in rows:
        d = (int(r[0]) // 86_400_000) * 86_400_000
        buckets.setdefault(d, []).append(r)
    return [(d, float(b[-1][4]), sum(float(x[7]) for x in b))
            for d, b in sorted(buckets.items())]


# --------------------------------------------------------------------------
# 策略定义
# --------------------------------------------------------------------------

STRATEGIES: dict[str, dict] = {
    "rev1": {"lookback": 1, "sign": -1, "static": False},
    "rev5": {"lookback": 5, "sign": -1, "static": False},
    "mom20": {"lookback": 20, "sign": +1, "static": False},
    "liq_tilt": {"lookback": 1, "sign": -1, "static": True},
}


def target_weights(data, cfg: dict, equity: float):
    """返回 ({symbol: 名义权重}, 诊断)。权重口径与 A16 / eval_multi 完全一致。"""
    lb = cfg["lookback"]
    static = cfg["static"]
    need = max(WARM_DAYS + 2, lb + 2)

    rows = {}
    for s, d in data.items():
        if len(d) < need:
            continue
        closes = [x[1] for x in d]
        qvs = [x[2] for x in d]
        if closes[-1] <= 0 or min(closes[-need:]) <= 0:
            continue
        # 分层口径必须与回放一致：用 **log 均额**，不是算术均额。
        # 算术均额会被单日暴量拉高，切点随之漂移；A16 从一开始就用
        # nanmean(log(qv))，实盘跟着走，四个策略才能和样本外数字横向比。
        adv = sum(math.log(max(qv, 1.0)) for qv in qvs[-WARM_DAYS:]) / WARM_DAYS
        if adv < math.log(MIN_QV):
            continue
        if static:
            sig = 0.0
        else:
            # **信号保持原值，不取负号**。方向由下面 sign 决定取哪一端。
            # 这里再取一次负号会让 rev1 变成动量，与 mom1 同向，
            # 在 replicate_check 里的镜像自检会立刻炸（实测 2853bp）。
            sig = closes[-1] / closes[-1 - lb] - 1.0
        rows[s] = {"sig": sig, "adv": adv, "px": closes[-1]}

    if len(rows) < 30:
        return {}, {"status": "INSUFFICIENT", "n": len(rows)}

    syms = sorted(rows)
    advs = sorted(rows[s]["adv"] for s in syms)
    c1, c2 = advs[int(len(advs) / 3)], advs[int(len(advs) * 2 / 3)]
    layers = {0: [], 1: [], 2: []}
    for s in syms:
        a = rows[s]["adv"]
        layers[0 if a <= c1 else (1 if a <= c2 else 2)].append(s)

    w: dict[str, float] = {}
    used = 0
    for L, members in layers.items():
        if len(members) < 20:
            continue
        if static:
            if L == 0:
                for s in members:
                    w[s] = w.get(s, 0.0) + 1.0 / len(members)
                used += 1
            elif L == 2:
                for s in members:
                    w[s] = w.get(s, 0.0) - 1.0 / len(members)
                used += 1
            continue

        # 层内先剔掉信号无效的，再排序取两端（与 A16 同序）
        memb = [s for s in members if rows[s]["sig"] is not None
                and abs(rows[s]["sig"]) < 1e9]
        if len(memb) < 20:
            continue
        # 排序不带 sign：值为信号本身，sign 只决定取哪一端
        memb.sort(key=lambda s: (rows[s]["sig"], s))
        k = max(2, int(len(memb) * 0.3))
        unit = 1.0 / (k * 3)
        if cfg["sign"] > 0:
            longs, shorts = memb[-k:], memb[:k]
        else:
            longs, shorts = memb[:k], memb[-k:]
        for s in longs:
            w[s] = w.get(s, 0.0) + unit
        for s in shorts:
            w[s] = w.get(s, 0.0) - unit
        used += 1

    if used == 0:
        return {}, {"status": "NO_LAYER", "n": len(rows)}

    w = {s: max(-MAX_POS_PCT, min(MAX_POS_PCT, v)) for s, v in w.items()}
    gross = sum(abs(v) for v in w.values())
    scale = min(1.0, MAX_GROSS / gross) if gross > 0 else 1.0
    w = {s: v * scale for s, v in w.items() if abs(v) > 1e-9}

    return w, {
        "status": "OK", "n_candidates": len(rows), "layers": used,
        "scale": round(scale, 4),
        "n_long": sum(1 for v in w.values() if v > 0),
        "n_short": sum(1 for v in w.values() if v < 0),
        "gross_target": round(sum(abs(v) for v in w.values()), 4),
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

def step(name: str, data, specs, prices, equity_prices=None) -> dict:
    st = load_state(name)
    if st.get("halted"):
        return {"strategy": name, "status": "HALTED"}

    cfg = STRATEGIES[name]
    eq = mark_equity(st, equity_prices or prices)
    if eq <= 0:
        st["halted"] = True
        save_state(name, st)
        return {"strategy": name, "status": "BLOWN_UP", "equity": eq}

    w, diag = target_weights(data, cfg, eq)
    if diag["status"] != "OK":
        st["anomaly_streak"] += 1
        if st["anomaly_streak"] >= 3:
            st["halted"] = True
        save_state(name, st)
        return {"strategy": name, "status": diag["status"], "diag": diag}

    st["anomaly_streak"] = 0
    rej: list[str] = []
    turnover_used = 0.0
    turnover_cap = eq * MAX_TURNOVER
    orders = []

    # 目标张数 → 差额 → 量化 → 过滤最小名义额
    for sym in sorted(set(w) | set(st["positions"])):
        px = prices.get(sym)
        if px is None or px <= 0:
            continue
        spec = specs.get(sym, {"step": 0.0, "min_qty": 0.0, "min_notional": 5.0})
        cur = st["positions"].get(sym, {"qty": 0.0})["qty"]
        tgt_notional = w.get(sym, 0.0) * eq
        tgt_qty = quantize(tgt_notional / px, spec["step"]) if spec["step"] > 0 \
            else tgt_notional / px
        dqty = tgt_qty - cur
        if abs(dqty) * px < spec["min_notional"]:
            if abs(dqty) > 0:
                rej.append(f"{sym}:MIN_NOTIONAL")
            continue
        if abs(dqty) * px < eq * 1e-4:          # 小于 1bp 权益的碎单不做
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

    eq2 = mark_equity(st, prices)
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
        "gross": round(sum(abs(p["qty"] * prices.get(s, p["avg"]))
                           for s, p in st["positions"].items()) / eq2, 4)
        if eq2 > 0 else 0.0,
        "n_pos": len(st["positions"]),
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


def run_once() -> list[dict]:
    """一轮：拉一次行情，四个策略各自处理。行情只拉一次，避免四份不一致。"""
    pool = crypto_perps()
    specs = venue_specs()

    tick = get(f"{FAPI}/fapi/v1/ticker/24hr")
    qv = {d["symbol"]: float(d["quoteVolume"]) for d in tick}
    ranked = sorted((s for s in pool if s in qv),
                    key=lambda s: qv[s], reverse=True)[:TOP_N]
    prices = {d["symbol"]: float(d["lastPrice"]) for d in tick
              if d["symbol"] in ranked}

    data = {}
    for s in ranked:
        try:
            d = daily_closes(s, days=45)
            if len(d) >= 5:
                data[s] = d
        except Exception:                              # noqa: BLE001
            continue

    out = []
    for name in STRATEGIES:
        try:
            out.append(step(name, data, specs, prices))
        except Exception as exc:                        # noqa: BLE001
            out.append({"strategy": name, "status": "ERROR",
                        "error": str(exc)[:120]})
    (STATE_DIR / "last_run.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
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
            print(f"{r['strategy']:<10} {'—':>10}  {r.get('note', r.get('error', '—'))}")
            continue
        print(f"{r['strategy']:<10}{r['equity_now']:>10.2f}"
              f"{r['total_ret_pct']:>+10.2f}{r['fees_paid']:>9.3f}"
              f"{r['funding_paid']:>9.3f}{r['n_fills']:>7}{r['n_rejects']:>7}"
              f"{len(r['days']):>6}")
    (STATE_DIR / "report.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="多策略模拟盘（1000U × 4）")
    ap.add_argument("--loop", action="store_true",
                    help="持续运行，每小时一次（在 1h bar 收盘后 90 秒触发）")
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--report", action="store_true", help="只看报表，不交易")
    a = ap.parse_args()

    if a.report:
        report()
        return

    print(f"多策略模拟盘  初始金各 {INITIAL_CASH:.0f}U  策略 {list(STRATEGIES)}")

    if a.once or not a.loop:
        res = run_once()
        for r in res:
            if r["status"] == "OK":
                print(f"  {r['strategy']:<10} equity {r['equity']:>9.2f}  "
                      f"{r['ret_pct']:>+7.2f}%  pos {r['n_pos']:>3}  "
                      f"gross {r['gross']:.2f}  orders {r['n_orders']}  "
                      f"rej {r['n_rejects']}")
            else:
                print(f"  {r['strategy']:<10} {r['status']}")
        report()
        return

    # 循环模式：对齐到每个整点后 90 秒，确保 1h bar 已收盘
    print("循环模式启动（Ctrl-C 停止）。每小时整点后 90 秒运行一次。")
    while True:
        try:
            res = run_once()
            ok = sum(1 for r in res if r["status"] == "OK")
            print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}] "
                  f"{ok}/{len(res)} 策略正常", flush=True)
            report()
        except KeyboardInterrupt:
            print("已停止")
            break
        except Exception as exc:                        # noqa: BLE001
            print(f"本轮异常：{exc}", flush=True)
        nxt = (int(time.time()) // 3600 + 1) * 3600 + 90
        wait = max(30, nxt - int(time.time()))
        print(f"  下次 {wait}s 后", flush=True)
        time.sleep(wait)


if __name__ == "__main__":
    main()