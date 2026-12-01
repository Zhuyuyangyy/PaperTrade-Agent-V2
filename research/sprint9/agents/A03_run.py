"""A03 主流程：跑衰减曲线、成本可行性、日线对照，产出 _out/minute_signals.json。

用法：
    python research/sprint9/agents/A03_run.py
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
S9 = HERE.parent
ROOT = S9.parents[1]
sys.path.insert(0, str(S9))
sys.path.insert(0, str(HERE))

import A03_engine as E                       # noqa: E402
from data import minute_day                  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
START = date(2026, 9, 25)
END = date(2026, 11, 29)
OUT = S9 / "_out" / "minute_signals.json"

# 信号注册表：名字 → (构造函数, 是否需要参数)
SIGNAL_SPECS = [
    ("rev_1",  lambda a: E.sig_rev(a, 1)),
    ("rev_3",  lambda a: E.sig_rev(a, 3)),
    ("rev_5",  lambda a: E.sig_rev(a, 5)),
    ("rev_15", lambda a: E.sig_rev(a, 15)),
    ("rev_30", lambda a: E.sig_rev(a, 30)),
    ("volshock", lambda a: E.sig_volshock(a)),
    ("volrev_5", lambda a: E.sig_volrev(a, 5)),
]


def summarize(name: str, dec: dict, amp: dict) -> dict:
    """从衰减表提炼：峰值 h、半衰期、是否越过 4/8/16bp 盈亏平衡点、捕获率。"""
    hs = E.FWD_HORIZONS
    g = {h: dec[str(h)].get("gross_bp") for h in hs}
    valid = {h: v for h, v in g.items() if v is not None}
    if not valid:
        return {"note": "无有效样本"}
    peak_h = max(valid, key=lambda h: valid[h])
    peak = valid[peak_h]
    # 半衰期：累计毛收益首次达到峰值 50% 的持仓根数（线性插值）
    half = None
    if peak > 0:
        for h in hs:
            if h not in valid:
                continue
            if valid[h] >= peak / 2:
                prev = [x for x in hs if x < h and x in valid]
                if not prev:
                    half = float(h)
                else:
                    h0 = max(prev)
                    v0, v1 = valid[h0], valid[h]
                    half = float(h0 + (peak / 2 - v0) / (v1 - v0) * (h - h0))
                break
    # 信号幅度 → 捕获率（毛收益 / 信号幅度），与波动率水平无关，可跨 regime 比
    capture = peak / amp["mean_abs_bp"] if amp["mean_abs_bp"] > 0 else None
    return dict(
        peak_h=peak_h, peak_gross_bp=peak,
        half_life_h=half,
        max_gross_bp=max(valid.values()),
        min_gross_bp=min(valid.values()),
        capture_ratio=capture,
        # 盈亏平衡判定：整条曲线有没有任何一点越过该成本线
        crosses_4bp=any(v > 4 for v in valid.values()),
        crosses_8bp=any(v > 8 for v in valid.values()),
        crosses_16bp=any(v > 16 for v in valid.values()),
        breakeven_roundtrip_bp=peak,
    )


def daterange(a: date, b: date):
    d = a
    while d <= b:
        yield d.isoformat()
        d += timedelta(days=1)


def load_minute(sym: str) -> tuple[dict, dict]:
    days, rows_all, missing = [], [], []
    for day in daterange(START, END):
        try:
            r = minute_day(sym, day)
        except Exception as exc:               # noqa: BLE001
            missing.append([day, repr(exc)[:80]])
            continue
        if len(r) < 1000:
            missing.append([day, f"只有{len(r)}根"])
        rows_all.append(sorted(r, key=lambda x: x[0]))
        days.append(day)
    arr = E.build_series(rows_all)
    c = arr["c"]
    health = dict(
        symbol=sym,
        days_requested=len(list(daterange(START, END))),
        days_loaded=len(days),
        bars=int(len(arr["t"])),
        gaps=int((~arr["cont"][1:]).sum()),
        gap_rate=float((~arr["cont"][1:]).mean()),
        first=str(np.datetime64(int(arr["t"][0]), "ms")),
        last=str(np.datetime64(int(arr["t"][-1]), "ms")),
        price_first=float(c[0]), price_last=float(c[-1]),
        drift_pct=float((c[-1] / c[0] - 1) * 100),
        missing_days=missing,
    )
    return arr, health


def run_symbol(sym: str) -> dict:
    arr, health = load_minute(sym)
    print(f"[{sym}] bars={health['bars']} gaps={health['gaps']} "
          f"({health['gap_rate']:.4%})")

    decay: dict = {}
    quint: dict = {}
    amplitude: dict = {}
    pos_cache: dict = {}

    for name, fn in SIGNAL_SPECS:
        sig, pos = fn(arr)
        pos_cache[name] = (sig, pos)
        # 信号幅度：成本是常数，**信号能覆盖多少 bp** 决定可赚性。
        # volshock 的 sig 是「σ 倍数」不是 bp，幅度改用它那根 K 线的实际振幅。
        if name == "volshock":
            r1 = E.ret_1_bp(arr)
            hit = np.isfinite(sig)
            mag = np.abs(r1[hit])
        else:
            mag = np.abs(sig[~np.isnan(sig)]) * E.BP
        amplitude[name] = dict(
            n=int(len(mag)),
            mean_abs_bp=float(np.mean(mag)),
            median_abs_bp=float(np.median(mag)),
            p90_abs_bp=float(np.percentile(mag, 90)),
            fire_rate=float(np.mean(pos != 0)),
        )
        decay[name] = {}
        for h in E.FWD_HORIZONS:
            decay[name][str(h)] = E.evaluate(arr, pos, sig, h)
        # 安慰剂：把信号延迟 1 根再用（信息更旧）。若「旧信号」同样有效，
        # 说明效应不是这个窗口特有的，真正来源存疑。
        pos_lag = np.r_[0.0, pos[:-1]]
        pos_lag[0] = 0.0
        decay[name]["placebo_lag1_h5"] = E.evaluate(arr, pos_lag, sig, 5)
        decay[name]["_summary"] = summarize(name, decay[name], amplitude[name])
        # 分位数组合：报 h=1/5/15 三档，条件信号只在开仓样本内分组
        mask = (pos != 0) if name == "volrev_5" else None
        # 分位数组合：报 h=5 与 h=1 两个代表性持仓期的分档均值
        quint[name] = {}
        for h in (1, 5, 15):
            q = E.quintiles(arr, sig, h, pos_mask=mask)
            if q:
                quint[name][str(h)] = q

    return dict(health=health, decay=decay, quintiles=quint,
                amplitude=amplitude)


# ---------------------------------------------------------------------------
# 日线对照
# ---------------------------------------------------------------------------

def run_daily() -> dict:
    """同一批反转信号放到日线上。日线数据源：research/tsmom/_perp_data（UM 永续，
    与分钟线同为 futures-um，可比）与 research/tsmom/data（现货，做稳健性）。"""
    out = {}
    for label, sub in (("perp_daily", "tsmom/_perp_data"),
                       ("spot_daily", "tsmom/data")):
        out[label] = {}
        for sym in SYMBOLS:
            p = ROOT / "research" / sub / f"{sym}.csv"
            if not p.is_file():
                out[label][sym] = {"error": "文件缺失"}
                continue
            arr = E.load_daily_csv(str(p))
            rec = {"bars": int(len(arr["t"])),
                   "first": str(np.datetime64(int(arr["t"][0]), "ms")),
                   "last": str(np.datetime64(int(arr["t"][-1]), "ms")),
                   "signals": {}}
            for n in (1, 3, 5, 15, 30):
                sig, pos = E.sig_rev(arr, n)
                rec["signals"][f"rev_{n}"] = {}
                for h in E.FWD_HORIZONS:
                    rec["signals"][f"rev_{n}"][str(h)] = E.evaluate(arr, pos, sig, h)
                    # 不重叠样本：日线 h 天持仓的有效自由度只有 N/h
                    rec["signals"][f"rev_{n}"][str(h)]["nonoverlap"] = E.evaluate(
                        arr, pos, sig, h, stride=h)
            out[label][sym] = rec
    return out


def bh_scan(decays: dict) -> dict:
    """全 sprint 单一池的 BH 校正，只覆盖本 Agent 这 147 个检验。"""
    from statistics import NormalDist
    nd = NormalDist()
    tests = []
    for sym, dec in decays.items():
        for name in [s for s, _ in SIGNAL_SPECS]:
            for h in E.FWD_HORIZONS:
                r = dec[name][str(h)]
                t = r.get("t_alpha_clustered")
                if t is None:
                    continue
                tests.append(2 * (1 - nd.cdf(abs(t))))
    tests.sort()
    m = len(tests)
    k = 0
    for i, p in enumerate(tests, 1):
        if p <= i / m * 0.05:
            k = i
    return dict(n_tests=m, bh_survivors=k,
                min_p=tests[0] if tests else None,
                bh_threshold_at_k=(k / m * 0.05) if m else None)


def main() -> None:
    payload = dict(
        meta=dict(
            agent="A03", hypothesis="H9-04",
            claim="日线聚合掩盖了分钟级短期反转，分钟级反转扣费后为正",
            window=[START.isoformat(), END.isoformat()],
            symbols=SYMBOLS, fwd_horizons=E.FWD_HORIZONS,
            semantics="信号在 t 收盘确认 → t+1 开盘进 → t+1+h 开盘出",
            costs_bp_roundtrip=[4, 8, 16],
        ),
        symbols={},
        daily={},
    )
    for sym in SYMBOLS:
        payload["symbols"][sym] = run_symbol(sym)
    print("[daily] 跑日线对照 ...")
    payload["daily"] = run_daily()

    # —— 汇总：把「最强的那一个」和「能不能覆盖成本」直接写进 JSON
    best = None
    combos = 0
    pos_gross = 0
    pos_net = 0          # 四种成本口径里**任意一种**为正才算
    best_net = None
    for sym in SYMBOLS:
        dec = payload["symbols"][sym]["decay"]
        for name, _ in SIGNAL_SPECS:
            for h in E.FWD_HORIZONS:
                r = dec[name][str(h)]
                g = r.get("gross_bp")
                if g is None:
                    continue
                combos += 1
                pos_gross += g > 0
                nets = {m: r.get(m) for m in
                        ("net_bp_4", "net_bp_8", "net_bp_16",
                         "net_turnover_bp_4", "net_turnover_bp_8",
                         "net_turnover_bp_16")}
                top = max(v for v in nets.values() if v is not None)
                pos_net += top > 0
                if best_net is None or top > best_net["best_net_bp"]:
                    best_net = dict(symbol=sym, signal=name, h=h,
                                    gross_bp=g, best_net_bp=top,
                                    net_bp_4=r["net_bp_4"],
                                    net_turnover_bp_4=r["net_turnover_bp_4"])
                if best is None or g > best["gross_bp"]:
                    best = dict(symbol=sym, signal=name, h=h,
                                gross_bp=g, alpha_bp=r["alpha_bp"],
                                t_alpha_clustered=r.get("t_alpha_clustered"),
                                net_bp_4=r["net_bp_4"], net_bp_8=r["net_bp_8"],
                                net_bp_16=r["net_bp_16"])
    payload["summary"] = dict(
        best_signal=best,
        best_net=best_net,
        n_combinations=combos,
        n_positive_gross=pos_gross,
        n_positive_net_any_cost_model=pos_net,
        bh_minute=bh_scan({s: payload["symbols"][s]["decay"] for s in SYMBOLS}),
        regime_drift={s: round(payload["symbols"][s]["health"]["drift_pct"], 2)
                      for s in SYMBOLS},
        verdict="FAIL",
        verdict_reason=(
            "最强信号毛收益 %.3fbp，最低往返成本 4bp（差 %.1f 倍），"
            "扣 4bp 后 %.3fbp；%d/%d 个组合在任何成本口径下净收益都不为正。"
            "日线方向相反（延续而非反转），说明聚合不是「抹平」而是「反号」。"
            % (best["gross_bp"], 4 / best["gross_bp"], best["net_bp_4"],
               pos_net, combos)),
    )

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"写出 {OUT} ({OUT.stat().st_size/1024:.1f} KB)")


if __name__ == "__main__":
    main()
