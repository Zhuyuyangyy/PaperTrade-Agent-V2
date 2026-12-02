"""mom20 + 截面纪律层：实时盘验证（只读行情 / 不下单）。

## 为什么单独跑这一个

A17 附 L 的唯一正面结论是：mom20 套上 `crosssec` 纪律层后
MDD 从 −40% 压到 −22%、Calmar +0.06 → +0.90。
但它是在 2024–2026 的回放上算出来的，有两个东西回放测不到：

1. **真实日频成本**：回放按 12bp 往返一刀切，实盘是 "4bp taker + 1bp 滑点"×换手，
   mom20 日均换手 0.79，实际成本可能高于假设。
2. **每日成交能不能落地**：234 条腿里有多少真正过了最小名义额，
   回放里是算出来的、不是成交出来的。

这个脚本把 raw 与 disc 两个账户并排跑，两者唯一的差别就是那层纪律。
若一周内 disc 的权益曲线没有比 raw 更平，那附 L 的结论就只在回放里成立。

## 两个口径必须分清

- **决策**（今天的 scale）= 在同一份 Gate 面板上**重算**整段历史后取最后一天，
  不是在账户权益上滚。这样它和回放逐日对得上，可审计。
- **记账**（今天的成交）= 复用 `live_gate.apply_weights`，
  不另写一份。历史上"分层实现写了两份"已经害我得出过一次错结论。

## BTC 400 日线

market_filter 需要 200 日均线，其他标的只拉 40 日。
所以 BTC 单独拉 400 日，再按日期对齐到 40 日的面板索引上。
对不齐就**关掉该规则并显式报警**，不许静默降级。
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

import live_gate as lg
import trader_skill as ts

HERE = Path(__file__).resolve().parent
DISC_STATE = HERE / "gate_disc_state"
MA_DAYS = 400
PANEL_DAYS = 90            # 面板长度：波动率目标需要 ≥10 日净收益，90 日留余量
COST_ONE_WAY = lg.FEE_TAKER + lg.SLIP_BPS * 1e-4       # 5bp，与记账同口径
RAW_NAME = "mom20_raw"
DISC_NAME = "mom20_disc"

CFG = {"lookback": 20, "sign": +1, "static": False}


# ----------------------------------------------------------------------
# 面板 + BTC 长历史
# ----------------------------------------------------------------------

def fetch_btc_long() -> dict[int, float]:
    """BTC 400 日收盘，用于 200 日均线。失败则返回空 dict。"""
    try:
        rows = json.loads(lg.get(
            f"/api/v4/futures/usdt/candlesticks?contract=BTC_USDT"
            f"&interval=1d&limit={MA_DAYS}"))
        return {int(r["t"]): float(r["c"]) for r in rows}
    except Exception as e:                                  # noqa: BLE001
        print(f"  !! BTC 长历史拉取失败：{type(e).__name__} {e}", flush=True)
        return {}


def rolling_mean(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    for t in range(n - 1, len(x)):
        seg = x[t - n + 1:t + 1]
        if np.isfinite(seg).all():
            out[t] = seg.mean()
    return out


def build_panel():
    """返回 syms, close, qv, ret(已对齐), ts(日期轴)。

    **日期轴用并集，不用交集。** 交集会被最新的合约拉塌：
    1018 个标的里总有刚上市几天的，一取交集面板就只剩 28 天，
    波动率目标、净收益历史全部算不出来（第一版就栽在这）。
    正确做法是取最近 PANEL_DAYS 天的并集日期，缺日用 NaN，
    缺失自然会被 build_weights 里的 np.isfinite 过滤掉。
    """
    syms_gate = lg.contracts()
    print(f"  合约池 {len(syms_gate)} 个", flush=True)
    rows: dict[str, list[dict]] = {}
    from concurrent.futures import ThreadPoolExecutor, as_completed
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=lg.WORKERS) as ex:
        futs = {ex.submit(lg.fetch_one, s, PANEL_DAYS): s for s in syms_gate}
        for fu in as_completed(futs):
            r = fu.result()
            if r:
                rows[r[0]] = r[1]
    print(f"  有效 {len(rows)}/{len(syms_gate)}  耗时 {time.time() - t0:.1f}s", flush=True)
    if len(rows) < 100:
        raise RuntimeError(f"有效标的过少 {len(rows)}")

    # 日期轴 = 各标的日子并集的最近 PANEL_DAYS 个
    all_ts = sorted({int(r["t"]) for rr in rows.values() for r in rr})
    ts_list = all_ts[-PANEL_DAYS:]
    tix = {t: i for i, t in enumerate(ts_list)}
    syms = sorted(rows)
    n_d, n_s = len(ts_list), len(syms)
    close = np.full((n_d, n_s), np.nan)
    qv = np.full((n_d, n_s), np.nan)
    for j, sym in enumerate(syms):
        for r in rows[sym]:
            i = tix.get(int(r["t"]))
            if i is None:
                continue
            c = float(r["c"])
            close[i, j] = c
            qv[i, j] = float(r["v"]) * c        # Gate 的 v 是币本位
    cov = np.isfinite(close).sum(axis=1)
    print(f"  日期轴 {n_d} 天（{ts_list[0]}..{ts_list[-1]}），"
          f"每日有效标的 {cov.min()}~{cov.max()}（中位 {int(np.median(cov))}）",
          flush=True)
    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    return syms, close, qv, ret, ts_list


def btc_ma_aligned(ts_list: list[int], btc_long: dict[int, float],
                   ma_window: int = 200) -> tuple[np.ndarray, bool]:
    """在 BTC 长历史上算均线，再切到面板日期轴。

    **必须这样做，不能把 400 天价格塞给模块让它自己算**：
    模块收到的 net 只有 90 天，均线却要 200 天收盘。让模块从 90 天里
    算 200 日均线，结果全 NaN，然后静默跳过过滤——第一版就是这样，
    日志还显示 filter: "on"，实际一天都没过滤。

    返回 (ma_on_panel_axis, ok)。ma 长度严格等于 len(ts_list)。
    """
    need = ma_window + 60                     # 均线起点留余量
    if not btc_long:
        print("  !! 无 BTC 长历史，market_filter 关闭", flush=True)
        return np.full(len(ts_list), np.nan), False
    hist = sorted(k for k in btc_long if k < ts_list[0])
    if len(hist) < need:
        print(f"  !! 面板起点前只有 {len(hist)} 日 BTC 历史（需 {need}），"
              f"market_filter 关闭", flush=True)
        return np.full(len(ts_list), np.nan), False
    ts_all = hist + list(ts_list)
    px_all = np.array([btc_long[k] for k in hist]
                      + [btc_long[t] for t in ts_list], float)
    ma_all = rolling_mean(px_all, ma_window)
    ma = ma_all[len(hist):]
    ok = np.isfinite(ma).sum() >= len(ts_list) - 2
    if not ok:
        print(f"  !! 均线有效值只覆盖 {int(np.isfinite(ma).sum())}/"
              f"{len(ts_list)} 日，market_filter 关闭", flush=True)
    return ma, ok


# ----------------------------------------------------------------------
# 决策：在同一份面板上重算历史净收益，取最后一天的 scale
# ----------------------------------------------------------------------

def net_series(syms: list[str], close: np.ndarray, qv: np.ndarray,
               ret: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """镜像 eval_multi.run 的核心循环，返回 (逐日净收益, 对齐后的价格)。

    **对齐口径**：t 日收盘定权，收益在 (t, t+1] 兑现，
    所以 net 记在 **t+1** 这一格（不是 t）。价格也用 t+1 的收盘。
    弄错一格，市场过滤器就会用「今天的收盘」判「昨天的仓位」，
    这是本项目最容易复发的一类错误。

    另外 adv 只取 t 及之前的 20 日（A17 口径），不含 t 当日。
    """
    from eval_multi import build_weights
    n_d, n_s = close.shape
    lb = CFG["lookback"]
    logq = np.log(np.maximum(qv, 1.0))
    net = np.full(n_d, np.nan)
    px = np.full(n_d, np.nan)
    prev = np.zeros(n_s)
    for t in range(max(22, lb + 1), n_d - 1):
        # 逐列算均额：整列无价的标的给 NaN；不用 np.nanmean 是为了避免
        # "Mean of empty slice" 在 1018 列上刷屏（每列都可能全 NaN）
        win = logq[max(0, t - 20):t]
        fin = np.isfinite(win)
        cnt = fin.sum(axis=0)
        adv = np.where(cnt > 0, np.where(fin, win, 0.0).sum(axis=0)
                       / np.maximum(cnt, 1), np.nan)
        with np.errstate(invalid="ignore", divide="ignore"):
            sig = close[t] / close[t - lb] - 1.0
        w = build_weights(sig, adv, qv[t], ret[t + 1], +1, False)
        if w is None:
            continue
        g = float(np.nansum(w * ret[t + 1]))
        turn = float(np.abs(w - prev).sum()) / 2.0
        net[t + 1] = g - turn * COST_ONE_WAY
        px[t + 1] = float(np.nanmean(close[t + 1]))
        prev = w
    return net, px


def today_scale(net: np.ndarray, price: np.ndarray,
                ma: np.ndarray | None) -> tuple[float, dict]:
    """在净收益序列上跑纪律层，返回最后一天的 scale 与触发统计。

    net / price / ma 三者必须**同长同索引**（都按 t+1 记账），
    所以统一用同一个布尔掩码切片，不能各自 -len() 截取。
    """
    if net.shape != price.shape:
        raise ValueError(f"net {net.shape} 与 price {price.shape} 长度不一致")
    m = np.isfinite(net) & np.isfinite(price)
    if ma is not None:
        if ma.shape != net.shape:
            raise ValueError(f"ma {ma.shape} 与 net {net.shape} 长度不一致")
        m &= np.isfinite(ma)
    if m.sum() < 30:
        return 1.0, {"status": "SHORT_HISTORY", "n": int(m.sum()), "need": 30}
    netv = net[m]
    pv = price[m]
    mv = ma[m] if ma is not None else None
    cfg = ts.preset("crosssec")
    rep = ts.apply(netv, pv, cfg, ma=mv)
    return float(rep.scale[-1]), {
        "events": rep.events, "n": int(m.sum()),
        "last_net_bp": round(float(netv[-1]) * 1e4, 1),
        "realized_vol": round(float(np.std(netv[-21:], ddof=1) * np.sqrt(365)), 4),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    args = ap.parse_args()

    lg.STATE = DISC_STATE          # 复用记账逻辑，只换状态目录
    DISC_STATE.mkdir(exist_ok=True)

    def one_round() -> dict:
        t0 = time.time()
        syms, close, qv, ret, ts_list = build_panel()
        btc_long = fetch_btc_long()
        btc_px = close[:, syms.index("BTCUSDT")].copy() if "BTCUSDT" in syms \
            else np.full(len(ts_list), np.nan)
        ma, filt_ok = btc_ma_aligned(ts_list, btc_long, 200)
        bar = datetime.fromtimestamp(ts_list[-1], tz=timezone.utc).strftime("%Y-%m-%d")

        net, _ = net_series(syms, close, qv, ret)
        scale, diag = today_scale(net, btc_px, ma if filt_ok else None)
        if not filt_ok:
            diag["filter"] = "DISABLED_NO_MA200"
        print(f"\n  bar={bar}  面板 {len(syms)}×{close.shape[0]}  "
              f"净收益有效 {int(np.isfinite(net).sum())} 日", flush=True)
        print(f"  今日 scale = {scale:.4f}   {diag}", flush=True)
        print(f"  BTC ${close[-1, syms.index('BTCUSDT')]:,.0f}  ", end="")
        if filt_ok:
            ref = btc_px[-2] if len(btc_px) >= 2 else btc_px[-1]
            state = "线上（允许持仓）" if ref > ma[-1] else "线下（空仓）"
            print(f"MA200 ${ma[-1]:,.0f}  昨收 ${ref:,.0f}  {state}", flush=True)
        else:
            print("MA200 不可用", flush=True)

        px = {s: float(close[-1, j]) for j, s in enumerate(syms)}
        # 今日目标权重：完全复用 live_gate.target_weights
        w, wdiag = lg.target_weights(syms, close, qv, CFG)
        if wdiag.get("status") != "OK":
            print(f"  权重计算失败：{wdiag}", flush=True)
            return {"bar": bar, "status": wdiag.get("status")}

        res = {"utc": datetime.now(timezone.utc).isoformat(), "bar": bar,
               "scale": scale, "diag": diag, "w_diag": wdiag, "accounts": {}}
        print(f"\n  {'账户':<12}{'权益':>10}{'收益%':>9}{'成交':>7}"
              f"{'gross':>8}{'可执行':>10}", flush=True)
        print("  " + "-" * 58, flush=True)
        for nm, ww in ((RAW_NAME, w),
                       (DISC_NAME, {k: v * scale for k, v in w.items()})):
            a = lg.apply_weights(nm, ww, px, bar)
            res["accounts"][nm] = a
            print(f"  {nm:<12}{a['equity']:>10.2f}{a['ret_pct']:>+9.2f}"
                  f"{a['orders']:>7}{a['gross']:>8.3f}"
                  f"{a['n_fillable']:>5}/{a['n_fillable'] + a['n_unfillable']:<4}",
                  flush=True)
        print(f"  耗时 {time.time() - t0:.1f}s", flush=True)

        (DISC_STATE / "latest.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        return res

    print("=" * 74, flush=True)
    print("mom20 纪律层实时验证（raw vs disc，只读行情）", flush=True)
    print("=" * 74, flush=True)
    if not args.loop:
        one_round()
        return
    while True:
        try:
            one_round()
        except KeyboardInterrupt:
            print("已停止", flush=True)
            break
        except Exception as e:                              # noqa: BLE001
            print(f"  本轮失败：{type(e).__name__} {str(e)[:160]}", flush=True)
        now = time.time()
        nxt = (now // 86400 + 1) * 86400 + 600
        wait = max(60, nxt - now)
        print(f"  下次 {wait / 3600:.2f}h 后（"
              f"{datetime.fromtimestamp(nxt, tz=timezone.utc).strftime('%m-%d %H:%M UTC')}）",
              flush=True)
        time.sleep(wait)


if __name__ == "__main__":
    main()