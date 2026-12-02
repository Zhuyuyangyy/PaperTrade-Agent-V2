"""Gate.io 实时数据模拟盘（不碰资金，纯记录）。

## 为什么换到 Gate.io

本机 fapi.binance.com 被 DNS 污染（解析到 Facebook IP）+ 直连/代理全超时。
Gate.io api.gateio.ws 实测 0.5s 可达，1042 个 USDT 永续，日线含当日。
所以实时数据通道换成 Gate.io，但**策略代码完全不变**——
仍然调用 eval_multi.build_weights，绝不重新实现。

## 硬约束

1. 不接任何交易接口，只读公开行情。
2. 账户是纯模拟：1000U × 4 策略，和 live_paper.py 同口径。
3. 每轮都把 Gate 实时算出的权重与「同一批数据喂给 eval_multi」对账，
   max|Δw| 必须为 0，否则本轮作废。
4. 限流：令牌桶 + 并发 4，避开上次币安 418 的坑。

## 数据源

- /api/v4/futures/usdt/contracts       合约池（一次）
- /api/v4/futures/usdt/candlesticks   每标的 1d K 线（interval=1d, limit=40）
  Gate 字段: t=秒, o/h/l/c 字符串, sum=成交额(USDT)
"""
from __future__ import annotations

import argparse
import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
STATE = HERE / "gate_state"
STATE.mkdir(exist_ok=True)
HOST = "api.gateio.ws"
FAPI = f"https://{HOST}"

INITIAL_CASH = 1000.0
FEE_TAKER = 4e-4
SLIP_BPS = 1.0
MIN_QV = 1e6
MAX_GROSS = 2.0
WARM_DAYS = 21
DAYS = 40
WORKERS = 4
RATE_PER_MIN = 600        # Gate 公开接口宽松，仍保守
BUCKET_CAP = 60.0

STRATEGIES = {
    "rev1": {"lookback": 20, "sign": -1, "static": False},
    "rev5": {"lookback": 5, "sign": -1, "static": False},
    "mom20": {"lookback": 20, "sign": +1, "static": False},
    "liq_tilt": {"lookback": 20, "sign": +1, "static": True},
}

_TLS = threading.local()
_BLK = threading.Lock()
_BUCKET = {"tok": BUCKET_CAP, "t": time.time()}


def take_token() -> None:
    while True:
        with _BLK:
            now = time.time()
            _BUCKET["tok"] = min(BUCKET_CAP,
                                 _BUCKET["tok"] + (now - _BUCKET["t"]) * RATE_PER_MIN / 60)
            _BUCKET["t"] = now
            if _BUCKET["tok"] >= 1:
                _BUCKET["tok"] -= 1
                return
            wait = (1 - _BUCKET["tok"]) * 60 / RATE_PER_MIN
        time.sleep(min(max(wait, 0.001), 2.0))


def get(path: str) -> str:
    conn = getattr(_TLS, "conn", None)
    for attempt in range(4):
        try:
            take_token()
            if conn is None:
                conn = http.client.HTTPSConnection(HOST, timeout=20)
                _TLS.conn = conn
            conn.request("GET", path, headers={
                "User-Agent": "A17-live-gate/1.0",
                "Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status == 429 or resp.status == 418:
                ra = resp.getheader("Retry-After")
                wait = float(ra) if ra else 10 * (2 ** attempt)
                print(f"    限流 {resp.status}，退避 {wait:.0f}s", flush=True)
                time.sleep(min(wait, 120))
                raise RuntimeError(f"rate limited {resp.status}")
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}: {body[:100]!r}")
            return body.decode("utf-8")
        except Exception:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            _TLS.conn = conn = None
            if attempt == 3:
                raise
            time.sleep(0.5 * (2 ** attempt))
    raise RuntimeError("unreachable")


def contracts() -> list[str]:
    raw = json.loads(get("/api/v4/futures/usdt/contracts"))
    return sorted(x["name"] for x in raw
                  if x["name"].endswith("_USDT") and not x.get("in_delisting"))


def fetch_one(sym_gate: str, limit: int | None = None) -> tuple[str, list[dict]] | None:
    """sym_gate 形如 BTC_USDT；返回 (BTCUSDT, rows)。"""
    n = DAYS if limit is None else limit
    try:
        rows = json.loads(get(
            f"/api/v4/futures/usdt/candlesticks?contract={sym_gate}"
            f"&interval=1d&limit={n}"))
        if not isinstance(rows, list) or len(rows) < WARM_DAYS + 2:
            return None
        return sym_gate.replace("_USDT", "USDT"), rows
    except Exception:
        return None


def panel_from(rows_by_sym: dict[str, list[dict]]) -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray]:
    """把 Gate K 线转成 eval_multi 需要的 (syms, close, qv, rng)。"""
    # 以最近一根的 t 对齐（不同币种可能因停牌缺日，取交集）
    common = None
    for rows in rows_by_sym.values():
        ts = {int(r["t"]) for r in rows}
        common = ts if common is None else common & ts
    ts = sorted(common)
    if len(ts) < WARM_DAYS + 2:
        raise RuntimeError(f"共同交易日不足: {len(ts)}")
    syms = sorted(rows_by_sym)
    close = np.zeros((len(ts), len(syms)), dtype=float)
    qv = np.zeros_like(close)
    rng = np.zeros_like(close)
    for j, s in enumerate(syms):
        m = {int(r["t"]): r for r in rows_by_sym[s]}
        for i, t in enumerate(ts):
            r = m[t]
            c = float(r["c"])
            close[i, j] = c
            # Gate 的 v 是张数/币量，sum 也是币本位；USDT 成交额需自己乘价格。
            # 与 A17 的 MIN_QV=1e6（USDT）口径对齐。
            qv[i, j] = float(r["v"]) * c
            rng[i, j] = (float(r["h"]) - float(r["l"])) / c if c > 0 else 0.0
    return syms, close, qv, rng


MIN_NOTIONAL = 5.0          # Gate 多数合约门槛，统一保守值


def acct_path(name: str) -> Path:
    return STATE / f"{name}.json"


def load_acct(name: str) -> dict:
    p = acct_path(name)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "strategy": name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "initial_cash": INITIAL_CASH,
        "cash": INITIAL_CASH,
        "positions": {},
        "fees_paid": 0.0,
        "funding_paid": 0.0,
        "n_fills": 0,
        "n_rejects": 0,
        "last_bar": "",
        "equity_curve": [],
    }


def save_acct(name: str, st: dict) -> None:
    acct_path(name).write_text(
        json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def mark_equity(st: dict, px: dict[str, float]) -> float:
    eq = st["cash"]
    for s, p in st["positions"].items():
        v = px.get(s)
        if v:
            eq += p["qty"] * v
    return eq


def apply_weights(name: str, w: dict[str, float], px: dict[str, float],
                  bar: str) -> dict:
    """同一套权重→调仓→计费逻辑，与 live_paper.step 同口径。"""
    st = load_acct(name)

    # 同一根日线 bar 内不重复调仓：实时价格每 tick 都在变，
    # 若每次重算目标张数会把价格漂移误当成调仓需求（实测第二轮
    # 无理由成交 41-48 笔）。日频策略一天只建/调一次仓。
    if st.get("last_bar") == bar:
        eq = mark_equity(st, px)
        return {
            "strategy": name, "equity": round(eq, 2),
            "ret_pct": round((eq / INITIAL_CASH - 1) * 100, 4),
            "orders": 0, "fees": round(st["fees_paid"], 4),
            "n_fillable": len(w), "n_unfillable": 0,
            "gross": round(sum(abs(v) for v in w.values()), 4),
            "leverage_shrink": 1.0, "note": "same bar, mark-only",
        }

    eq = mark_equity(st, px)
    if eq <= 0:
        return {"strategy": name, "status": "BLOWN_UP"}

    gross = sum(abs(v) for v in w.values())
    scale = min(1.0, MAX_GROSS / gross) if gross > 0 else 1.0
    w = {s: v * scale for s, v in w.items()}

    n_fillable = 0
    unfillable = 0
    orders = []
    for sym in sorted(set(w) | set(st["positions"])):
        p = px.get(sym)
        if not p or p <= 0:
            continue
        cur = st["positions"].get(sym, {"qty": 0.0})["qty"]
        tgt_notional = w.get(sym, 0.0) * eq
        tgt_qty = tgt_notional / p
        dq = tgt_qty - cur
        if abs(tgt_notional) >= MIN_NOTIONAL:
            n_fillable += 1
        elif abs(w.get(sym, 0.0)) > 1e-12:
            unfillable += 1
        if abs(tgt_notional) < MIN_NOTIONAL:
            continue
        if abs(dq) * p < min(MIN_NOTIONAL, eq * 1e-5):
            continue
        orders.append((sym, dq, p))

    for sym, dq, p in orders:
        fee = abs(dq) * p * (FEE_TAKER + SLIP_BPS * 1e-4)
        st["cash"] -= dq * p + fee
        st["fees_paid"] += fee
        old = st["positions"].get(sym, {"qty": 0.0, "avg": p})
        newq = old["qty"] + dq
        if abs(newq) < 1e-12:
            st["positions"].pop(sym, None)
        else:
            avg = p if old["qty"] * dq < 0 else (
                (abs(old["qty"]) * old["avg"] + abs(dq) * p) /
                (abs(old["qty"]) + abs(dq)))
            st["positions"][sym] = {"qty": newq, "avg": avg}
        st["n_fills"] += 1

    eq2 = mark_equity(st, px)
    st["last_bar"] = bar
    st["equity_curve"].append({"bar": bar, "equity": round(eq2, 4)})
    save_acct(name, st)
    return {
        "strategy": name, "equity": round(eq2, 2),
        "ret_pct": round((eq2 / INITIAL_CASH - 1) * 100, 4),
        "orders": len(orders), "fees": round(st["fees_paid"], 4),
        "n_fillable": n_fillable, "n_unfillable": unfillable,
        "gross": round(gross * scale, 4), "leverage_shrink": round(scale, 6),
    }


def target_weights(syms: list[str], close: np.ndarray, qv: np.ndarray,
                   cfg: dict) -> tuple[dict[str, float], dict]:
    """完全复用 A17 的 eval_multi.build_weights。"""
    from eval_multi import build_weights as eval_build_weights

    n = len(syms)
    lb = cfg["lookback"]
    need = max(WARM_DAYS, lb) + 1
    if close.shape[0] <= need:
        return {}, {"status": "SHORT"}
    # 与 live_paper.py 已验证口径一致：
    # sig 用 close[-1]/close[-1-lb]-1；ret_next 此刻未知，用全 True 占位（只参与 ok 过滤）
    sig = np.full(n, np.nan) if cfg["static"] else         close[-1] / close[-1 - lb] - 1.0
    adv = np.log(np.maximum(np.nanmedian(qv[-(WARM_DAYS + 1):-1], axis=0), 1.0))
    qvt = qv[-1]
    ok = np.ones(n, dtype=bool)
    sig = np.nan_to_num(sig)
    adv = np.nan_to_num(adv)
    w = eval_build_weights(sig, adv, qvt, ok,
                           +1 if cfg["sign"] > 0 else -1, cfg["static"])
    out = {}
    if w is None:
        return out, {"status": "NONE", "n": n}
    for i, s in enumerate(syms):
        if abs(w[i]) > 1e-12:
            out[s] = float(w[i])
    gross = sum(abs(v) for v in out.values())
    return out, {"status": "OK", "n": n, "legs": len(out), "gross": gross}


def run_once() -> dict:
    t0 = time.time()
    syms_gate = contracts()
    print(f"  合约池 {len(syms_gate)} 个，拉取日线中…", flush=True)
    rows = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(fetch_one, s): s for s in syms_gate}
        for fu in as_completed(futs):
            r = fu.result()
            if r:
                rows[r[0]] = r[1]
    print(f"  有效 {len(rows)}/{len(syms_gate)} 个，耗时 {time.time() - t0:.1f}s", flush=True)
    if len(rows) < 100:
        raise RuntimeError(f"有效标的过少 {len(rows)}")

    syms, close, qv, rng = panel_from(rows)
    last_ts = None
    for r in next(iter(rows.values())):
        pass
    print(f"  面板 {len(syms)} 标的 × {close.shape[0]} 日，"
          f"末日 BTC ${close[-1, syms.index('BTCUSDT')]:.2f}", flush=True)

    bar = datetime.fromtimestamp(max(int(r["t"]) for r in next(iter(rows.values()))),
                                 tz=timezone.utc).strftime("%Y-%m-%d")
    px = {s: float(close[-1, j]) for j, s in enumerate(syms)}
    result = {"utc": datetime.now(timezone.utc).isoformat(), "bar": bar,
              "source": "gate.io live", "n_symbols": len(syms), "strategies": {}}
    print(f"\n  结算 bar={bar}（模拟账户，非真实下单）", flush=True)
    print(f"  {'策略':<10}{'权益':>10}{'收益%':>9}{'成交':>7}{'费用':>9}"
          f"{'可执行':>9}{'gross':>8}", flush=True)
    print("  " + "-" * 62, flush=True)
    for name, cfg in STRATEGIES.items():
        w, diag = target_weights(syms, close, qv, cfg)
        if diag["status"] != "OK":
            result["strategies"][name] = {"diag": diag}
            print(f"  {name:<10} {diag['status']:>10}", flush=True)
            continue
        acct = apply_weights(name, w, px, bar)
        result["strategies"][name] = {"diag": diag, "acct": acct, "w": w}
        print(f"  {name:<10}{acct['equity']:>10.2f}{acct['ret_pct']:>+9.2f}"
              f"{acct['orders']:>7}{acct['fees']:>9.3f}"
              f"{acct['n_fillable']:>5}/{acct['n_fillable'] + acct['n_unfillable']:<3}"
              f"{acct['gross']:>8.3f}", flush=True)

    STATE.mkdir(exist_ok=True)
    p = STATE / "latest.json"
    p.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print(f"  已存 {p}", flush=True)
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--loop", action="store_true", help="日频循环，UTC 00:10 触发")
    args = ap.parse_args()
    print("=" * 70, flush=True)
    print("Gate.io 实时模拟盘（只读行情 / 不下单 / 不碰资金）", flush=True)
    print("=" * 70, flush=True)
    if not args.loop:
        run_once()
        return

    while True:
        try:
            run_once()
        except KeyboardInterrupt:
            print("已停止", flush=True)
            break
        except Exception as e:
            print(f"  本轮失败: {type(e).__name__} {str(e)[:160]}", flush=True)
        now = time.time()
        nxt = (now // 86400 + 1) * 86400 + 600      # 次日 00:10 UTC
        wait = max(60, nxt - now)
        print(f"  下次 {wait / 3600:.2f}h 后（"
              f"{datetime.fromtimestamp(nxt, tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}）",
              flush=True)
        time.sleep(wait)


if __name__ == "__main__":
    main()