"""H9-10 预注册统计套利研究；只读缓存，只写 research/sprint9/。"""
from __future__ import annotations

import json
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import f as f_dist

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parent
ROOT = SPRINT.parents[1]
CACHE = SPRINT / "_cache"
OUT = SPRINT / "_out"
PREREG = OUT / "statarb.json"
UNIVERSE = OUT / "universe.json"
RESULT = OUT / "statarb.json"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "AVAXUSDT", "ADAUSDT"]
CUTOFF = pd.Timestamp("2026-10-31")
FORMATION = 60
VALIDATION = 20
HOLD = 5
RNG = np.random.default_rng(20261201)


def load_cache(symbol: str) -> pd.DataFrame:
    rows = []
    for path in sorted((CACHE / "daily" / symbol).glob("*.zip")):
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if not name.endswith(".csv"):
                    continue
                for line in zf.read(name).decode("utf-8", errors="replace").splitlines():
                    if not line or line[0].isalpha():
                        continue
                    p = line.split(",")
                    if len(p) < 8:
                        continue
                    t = int(p[0])
                    if t > 10**14:
                        t //= 1000
                    rows.append((t, float(p[1]), float(p[2]), float(p[3]),
                                 float(p[4]), float(p[5]), float(p[7])))
    df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "volume", "qv"])
    df["date"] = pd.to_datetime(df.t, unit="ms", utc=True).dt.floor("D").dt.tz_localize(None)
    df = df.drop_duplicates("date").sort_values("date").set_index("date")
    return df.loc[df.index <= CUTOFF]


def adf_critical(n: int, k: int = 1) -> tuple[float, float, float]:
    # MacKinnon (1990) response-surface asymptotic/finite-sample constants,
    # interpolated conservatively for the 60-252 day samples used here.
    nodes = np.array([25, 50, 60, 100, 250])
    table = np.array([[-4.12, -3.55, -3.24], [-4.01, -3.46, -3.16],
                      [-3.97, -3.41, -3.13], [-3.73, -3.17, -2.91],
                      [-3.43, -2.86, -2.57]])
    n = int(np.clip(n, nodes[0], nodes[-1]))
    vals = np.array([np.interp(n, nodes, table[:, j]) for j in range(3)])
    if k > 1:
        vals -= 0.10 * (k - 1)
    return tuple(float(v) for v in vals)


def adf(x: np.ndarray, maxlags: int = 5):
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 12 or not np.isfinite(x).all() or np.std(x) < 1e-12:
        return {"stat": None, "p_approx": 1.0, "lag": None, "n": n,
                "reject_5pct": False, "critical_5pct": adf_critical(n)[1]}
    best = None
    for lag in range(maxlags + 1):
        if n - lag - 2 < 15:
            continue
        y = np.diff(x)
        X = [np.ones(n - lag - 1), x[lag:-1]]
        for j in range(1, lag + 1):
            X.append(y[lag - j:n - j - 1])
        X = np.column_stack(X)
        beta = np.linalg.lstsq(X, y[lag:], rcond=None)[0]
        resid = y[lag:] - X @ beta
        s2 = float(resid @ resid / max(1, len(y) - lag - X.shape[1]))
        cov = s2 * np.linalg.pinv(X.T @ X)
        se = float(np.sqrt(cov[1, 1]))
        if se == 0:
            continue
        stat = float(beta[1] / se)
        aic = len(y[lag:]) * np.log(max(resid @ resid / len(y[lag:]), 1e-30)) + 2 * X.shape[1]
        if best is None or aic < best[0]:
            best = (aic, stat, lag)
    if best is None:
        return {"stat": None, "p_approx": 1.0, "lag": None, "n": n,
                "reject_5pct": False, "critical_5pct": adf_critical(n)[1]}
    _, stat, lag = best
    c5 = adf_critical(n - lag, 2)[1]
    return {"stat": stat, "p_approx": None, "lag": lag, "n": n,
            "reject_5pct": bool(stat < c5), "critical_5pct": c5,
            "method": "AIC-selected ADF, constant only, MacKinnon finite-sample 5% CV"}


def half_life(x: np.ndarray) -> float:
    x = np.asarray(x, float)
    if len(x) < 10:
        return float("inf")
    phi = float(np.polyfit(x[:-1], x[1:], 1)[0])
    if phi <= 0:
        return 0.0
    if phi >= 1:
        return float("inf")
    return float(-np.log(2) / np.log(phi))


def fit_spread(logy: np.ndarray, factors: np.ndarray):
    X = np.column_stack([np.ones(len(logy)), factors])
    beta = np.linalg.lstsq(X, logy, rcond=None)[0]
    return beta, logy - X @ beta


def chow(logy: np.ndarray, factors: np.ndarray):
    n = len(logy)
    if n < 40:
        return {"stat": None, "p_value": None, "n": n}
    X = np.column_stack([np.ones(n), factors])
    k = X.shape[1]
    pooled = logy - X @ np.linalg.lstsq(X, logy, rcond=None)[0]
    ssr0 = float(pooled @ pooled)
    ssr1 = 0.0
    mid = n // 2
    for sl in (slice(0, mid), slice(mid, n)):
        Xs, ys = X[sl], logy[sl]
        r = ys - Xs @ np.linalg.lstsq(Xs, ys, rcond=None)[0]
        ssr1 += float(r @ r)
    df2 = n - 2 * k
    stat = ((ssr0 - ssr1) / k) / (ssr1 / df2) if ssr1 > 0 else float("inf")
    return {"stat": float(stat), "p_value": float(f_dist.sf(stat, k, df2)),
            "n": n, "split_date_index": mid, "df": [k, df2]}


def nw_mean_ci(x: np.ndarray, lag: int = HOLD):
    x = np.asarray(x, float)
    n = len(x)
    if n < 3 or np.std(x) == 0:
        return {"mean": float(np.mean(x)) if n else None, "t_nw": None,
                "ci95": None, "n": n}
    xc = x - x.mean()
    gamma0 = float(xc @ xc / n)
    var = gamma0
    for l in range(1, min(lag, n - 1) + 1):
        g = float(xc[l:] @ xc[:-l] / n)
        var += 2 * (1 - l / (lag + 1)) * g
    se = np.sqrt(max(var / n, 0))
    mean = float(x.mean())
    t = mean / se if se > 0 else None
    return {"mean": mean, "std_iid": float(np.std(x, ddof=1)),
            "se_nw": float(se), "t_nw": float(t) if t is not None else None,
            "ci95_nw": [float(mean - 1.96 * se), float(mean + 1.96 * se)], "n": n}


def block_bootstrap_ci(x: np.ndarray, block: int = 10, reps: int = 5000):
    x = np.asarray(x, float)
    if len(x) < 10:
        return None
    blocks = [x[i:i + block] for i in range(0, len(x), block)]
    nb = len(blocks)
    means = np.empty(reps)
    for i in range(reps):
        idx = RNG.integers(0, nb, nb)
        means[i] = np.concatenate([blocks[j] for j in idx]).mean()
    return {"block_days": block, "reps": reps,
            "ci95": [float(np.quantile(means, .025)), float(np.quantile(means, .975))],
            "p_boot_le_0": float((np.sum(means <= 0) + 1) / (reps + 1))}


def trade_pair(df: pd.DataFrame, y: str, factor_symbols: list[str], cost_bp: float):
    logy = np.log(getattr(df, y).close)
    factors = np.column_stack([np.log(getattr(df, s).close) for s in factor_symbols])
    common = pd.concat([getattr(df, y).close] + [getattr(df, s).close for s in factor_symbols],
                       axis=1, keys=[y] + factor_symbols).dropna()
    if len(common) < FORMATION + VALIDATION + HOLD + 10:
        return {"status": "INSUFFICIENT", "n_common": len(common)}
    n = len(common)
    beta, residual = fit_spread(logy.values[:FORMATION], factors[:FORMATION])
    initial = adf(residual)
    initial_hl = half_life(residual)
    validation_residual = logy.values[FORMATION:FORMATION + VALIDATION] - np.column_stack(
        [np.ones(VALIDATION), factors[FORMATION:FORMATION + VALIDATION]]) @ beta
    validation = adf(validation_residual)
    initial_ok = initial["reject_5pct"] and validation["reject_5pct"] and initial_hl <= 20

    # Diagnostics-only shadow path is computed even when the initial gate fails.
    trades, skipped_liquidity, skipped_missing = [], 0, 0
    block_stats, beta_rows = [], []
    for b in range(FORMATION, n - VALIDATION + 1, VALIDATION):
        e = min(b + VALIDATION, n)
        if e - b < VALIDATION:
            continue
        bfit, sfit = fit_spread(logy.values[b - FORMATION:b], factors[b - FORMATION:b])
        mu, sd = float(sfit.mean()), float(sfit.std(ddof=1))
        s = logy.values[b:e] - np.column_stack([np.ones(e - b), factors[b:e]]) @ bfit
        block_stats.append({"start": str(common.index[b].date()), "end": str(common.index[e - 1].date()),
                            "beta_btc": float(bfit[1]),
                            "beta_eth": float(bfit[2]) if len(factor_symbols) > 1 else 0.0,
                            "adf": adf(s), "half_life": half_life(s), "residual_mean": float(s.mean()),
                            "residual_std": float(s.std())})
        if sd <= 1e-12:
            continue
        z = (s - mu) / sd
        t = b
        while t <= e - HOLD - 1:
            if z[t - b] >= 2:
                direction = -1
            elif z[t - b] <= -2:
                direction = 1
            else:
                t += 1
                continue
            entry_idx, planned_exit = t + 1, t + 1 + HOLD
            liq_symbols = [y] + factor_symbols
            liq_ok = all(float(getattr(df, s).qv.iloc[t - VALIDATION + 1:t + 1].median()) >= 50e6
                         for s in liq_symbols)
            if not liq_ok:
                skipped_liquidity += 1
                t += 1
                continue
            exit_idx = planned_exit
            for q in range(t + 1, planned_exit):
                if abs(z[q - b]) < 1e-12:
                    exit_idx = q + 1
                    break
            if exit_idx >= n:
                skipped_missing += 1
                break
            w = np.r_[1.0, bfit[1:]]
            gross = float(np.abs(w).sum())
            w = w / gross
            leg_ret = np.r_[logy.iloc[exit_idx] - logy.iloc[entry_idx],
                            (factors[exit_idx] - factors[entry_idx])]
            gross_ret = float(direction * (w @ leg_ret))
            cost = float((cost_bp / 1e4) * np.abs(w).sum() * 2)
            trades.append({"entry": str(common.index[entry_idx].date()),
                           "exit": str(common.index[exit_idx].date()), "direction": direction,
                           "gross": gross_ret, "cost": cost, "net": gross_ret - cost,
                           "holding_days": int(exit_idx - entry_idx),
                           "legs": w.tolist(), "leg_returns": leg_ret.tolist()})
            t = exit_idx
    oos = np.array([r["net"] for r in trades])
    gross_oos = np.array([r["gross"] for r in trades])
    final_start = max(FORMATION, n - 252)
    fb, fr = fit_spread(logy.values[final_start:], factors[final_start:])
    final_adf = adf(fr)
    final_hl = half_life(fr)
    fail_frac = float(np.mean([not b["adf"]["reject_5pct"] for b in block_stats])) if block_stats else 1.0
    structure = chow(logy.values[final_start:], factors[final_start:])
    first_half = np.array([b["beta_btc"] for b in block_stats[:len(block_stats)//2]])
    second_half = np.array([b["beta_btc"] for b in block_stats[len(block_stats)//2:]])
    beta_shift = (float(np.mean(second_half) - np.mean(first_half)) if len(first_half) and len(second_half) else None)
    structural_ok = bool(structure["p_value"] is not None and structure["p_value"] >= .05)
    avg_qv = {s: float(getattr(df, s).qv.mean()) for s in [y] + factor_symbols}
    recent_qv = {s: float(getattr(df, s).qv.iloc[-20:].median()) for s in [y] + factor_symbols}
    hist_liq_ok = all(v >= 100e6 for v in avg_qv.values())
    trade_liq_ok = hist_liq_ok and all(v >= 50e6 for v in recent_qv.values())
    reasons = []
    if not initial_ok:
        reasons.append("initial_formation_or_validation_stationarity_or_half_life_failed")
    if fail_frac > .25:
        reasons.append("oos_block_stationarity_failure_rate_gt_25pct")
    if not final_adf["reject_5pct"] or final_hl > 20:
        reasons.append("final_252d_stationarity_or_half_life_failed")
    if not structural_ok:
        reasons.append("chow_structural_break")
    if not trade_liq_ok:
        reasons.append("high_liquidity_gate_failed")
    if len(oos) < 10:
        reasons.append("fewer_than_10_nonoverlapping_trades")
    if len(oos) and nw_mean_ci(oos)["ci95_nw"] is not None and nw_mean_ci(oos)["ci95_nw"][1] <= 0:
        reasons.append("cost_adjusted_mean_not_positive")

    # Single-leg failure: remove one hedge leg at a time; positive/negative shocks.
    leg_risks = []
    for j, sym in enumerate([y] + factor_symbols):
        if not trades:
            continue
        vals = np.array([r["legs"][j] * r["leg_returns"][j] * r["direction"] for r in trades])
        signed_qty = np.array([r["direction"] * r["legs"][j] for r in trades])
        adverse20 = -.20 * np.abs(signed_qty)
        leg_risks.append({"leg": sym, "pnl_mean": float(vals.mean()),
                          "pnl_min": float(vals.min()), "pnl_max": float(vals.max()),
                          "worst_date": trades[int(np.argmin(vals))]["exit"],
                          "max_abs_weight": float(np.abs(signed_qty).max()),
                          "worst_single_leg_adverse_20pct_shock": float(adverse20.min()),
                          "short_exposure_trade_fraction": float(np.mean(signed_qty < 0)),
                          "stress_note": "单腿20%不利冲击按-20%*绝对名义计；做空腿上涨损失无上限，日线不能排除强平"})
    return {"status": "FAIL" if reasons else "PASS", "n_common": n,
            "date_start": str(common.index[0].date()), "date_end": str(common.index[-1].date()),
            "initial_formation": {"beta": beta.tolist(), "adf": initial, "half_life": initial_hl},
            "initial_validation_adf": validation, "initial_gate_pass": bool(initial_ok),
            "final_252d": {"start": str(common.index[final_start].date()), "beta": fb.tolist(),
                           "adf": final_adf, "half_life": final_hl},
            "oos_blocks": block_stats, "oos_adf_failure_fraction": fail_frac,
            "structure_break": structure, "beta_btc_first_second_half_mean_shift": beta_shift,
            "liquidity": {"avg_daily_qv": avg_qv, "recent_20d_median_qv": recent_qv,
                          "historical_gate_pass": bool(hist_liq_ok), "recent_gate_pass": bool(trade_liq_ok)},
            "execution": {"n_trades": len(trades), "skipped_liquidity": skipped_liquidity,
                          "skipped_missing_exit": skipped_missing, "trades": trades,
                          "shadow_only": not initial_ok},
            "performance": {"gross": nw_mean_ci(gross_oos), "net": nw_mean_ci(oos),
                            "net_cost_stress": nw_mean_ci(gross_oos - 2 * np.array([r["cost"] for r in trades])),
                            "net_block_bootstrap": block_bootstrap_ci(oos),
                            "total_net_log_return": float(oos.sum()),
                            "positive_fraction": float(np.mean(oos > 0)) if len(oos) else None,
                            "max_drawdown_proxy": float(min(0.0, np.min(np.cumsum(oos)))) if len(oos) else None},
            "single_leg_risk": leg_risks, "failure_reasons": reasons}


def json_safe(value):
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_safe(v) for v in value]
    if isinstance(value, (np.floating, float)) and not np.isfinite(value):
        return None
    if isinstance(value, np.integer):
        return int(value)
    return value


def main():
    doc = json.loads(PREREG.read_text(encoding="utf-8"))
    pre = doc.get("preregistration", doc)
    universe = {r["symbol"]: r for r in json.loads(UNIVERSE.read_text(encoding="utf-8"))["records"]}
    frames = {s: load_cache(s) for s in SYMBOLS}
    pair_results = {}
    for pair in pre["candidate_rule"]["pairs"]:
        y, fs = pair["y"], pair["legs"]
        cols = [y] + fs
        aligned = pd.concat([frames[s][["open", "high", "low", "close", "qv"]].add_prefix(s + "_")
                             for s in cols], axis=1, join="inner").dropna()
        if len(aligned) < FORMATION + VALIDATION + HOLD:
            pair_results[pair["id"]] = {"status": "INSUFFICIENT", "n_common": len(aligned)}
            continue
        # Build the return engine's expected close/qv columns.
        df = pd.DataFrame(index=aligned.index)
        for s in cols:
            for c in ["open", "high", "low", "close", "qv"]:
                df[c if s == y else s + "_" + c] = aligned[s + "_" + c]
        # The engine expects uniform names; preserve assets separately by multi-prefix.
        engine = pd.DataFrame(index=aligned.index)
        for s in cols:
            for c in ["open", "high", "low", "close", "qv"]:
                engine[s + "_" + c] = aligned[s + "_" + c]
        # Adapt pair function through a lightweight per-symbol frame view.
        class AssetView:
            def __init__(self, symbol, src):
                self.close = src[symbol + "_close"]
                self.qv = src[symbol + "_qv"]
        class View:
            def __init__(self, src):
                self.src = src
                self.index = src.index
                for s in cols:
                    setattr(self, s, AssetView(s, src))
        result = trade_pair(View(engine), y, fs, pre["candidate_rule"]["cost"]["base_one_way_bp_per_leg"])
        calendar = pd.date_range(engine.index.min(), engine.index.max(), freq="D")
        missing_dates = [str(x.date()) for x in calendar.difference(engine.index)]
        expected_days = len(calendar)
        result.update({"y": y, "factor_legs": fs, "economic_reason": pair["reason"],
                       "universe_record": universe.get(y),
                       "data_quality": {"unique_dates": len(engine), "calendar_days": expected_days,
                                        "missing_calendar_days": expected_days - len(engine),
                                        "missing_dates": missing_dates,
                                        "all_prices_positive": bool((engine[[s + "_close" for s in cols]] > 0).all().all()),
                                        "all_qv_nonnegative": bool((engine[[s + "_qv" for s in cols]] >= 0).all().all())}})
        pair_results[pair["id"]] = result
    n_pass = sum(r["status"] == "PASS" for r in pair_results.values())
    verdict = "PASS" if n_pass else ("INSUFFICIENT" if all(r["status"] == "INSUFFICIENT" for r in pair_results.values()) else "FAIL")
    result = {"hypothesis_id": "H9-10", "owner": "A08", "generated_at": datetime.now(timezone.utc).isoformat(),
              "verdict": verdict, "preregistration": pre, "pairs": pair_results,
              "governance": {"n_pre_registered_pairs": len(pair_results), "n_pairs_passed": n_pass,
                             "full_pairwise_search": False, "candidate_rule_frozen_before_results": True,
                             "bh_pool_note": "4项高度相关检验，仍需全sprint单一BH池；本文件不单独宣称BH显著",
                             "funding_omitted": True, "short_feasibility": "PROXY_ONLY",
                             "limitations": ["日线不能验证盘口/借券/保证金/强平", "未计资金费，净收益为乐观值",
                                             "结构断点使用最终252日Chow诊断，不用于挑选参数", "beta按形成期固定，验证期不重拟合"]}}
    RESULT.write_text(json.dumps(json_safe(result), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({"verdict": verdict, "pairs": {k: {"status": v["status"], "trades": v.get("execution", {}).get("n_trades"),
                                                      "net_mean": v.get("performance", {}).get("net", {}).get("mean"),
                                                      "reasons": v.get("failure_reasons")} for k, v in pair_results.items()}}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.exit(main())
