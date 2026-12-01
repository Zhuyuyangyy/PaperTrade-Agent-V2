"""Sprint 9 / A06: PIT fixed-pool cross-sectional factor experiment.

Primary hypothesis H9-01: low-liquidity assets show short-horizon reversal
while high-liquidity assets show daily/monthly momentum. Five factors and three
liquidity tiers were specified before this run. The pool is frozen at the
2023-06-30 signal date using the existing 2023-06 screen; no later entrants.
Only cached CSV files are read. Missing observations are never interpolated.

Monthly returns use the signal-month close to the last available close in the
next month. A genuine delisting is identified from _month_index.json ending
before 2026-10, not from a truncated CSV. Delisting scenarios apply 0%, -20%,
or -50% to the return through the last observed close. A missing month while
the index says the contract remained listed is a data gap and is excluded.

Costs are 8bp per one-way change in portfolio weight on each long/short leg;
16bp is a sensitivity. The feasible short leg uses the top-50% ADV proxy for
short availability, not a claim that borrow was actually available.
"""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
import data as D  # noqa: E402

CACHE = D.CACHE / "xsec_daily"
OUT = D.CACHE.parent / "_out"
ANCHOR = "2023-06-30"
TEST_START = "2023-07"
TEST_END = "2026-10"
COST_BP = 8.0
MIN_ROWS = 8
SEED = 20261201
SCEN = {"opt0": 0.0, "neu20": -0.20, "pes50": -0.50}
FACTORS = {
    "rev5": "过去5日收益取负（短期反转）",
    "mom30_rel": "过去30日收益减当月横截面均值（相对动量）",
    "liquidity": "log10(30日成交额中位数)取负（非流动性）",
    "vol20": "过去20日已实现波动率，年化",
    "volchg": "5日均成交量/30日均成交量",
}
TIERS = ("LOW", "MID", "HIGH")


def load_panel():
    selection = {x["symbol"]: x for x in json.loads(
        (OUT / "selection.json").read_text(encoding="utf-8"))["symbols"]}
    index = json.loads((CACHE / "_month_index.json").read_text(encoding="utf-8"))
    series, provenance = {}, {}
    for f in sorted(CACHE.glob("*.csv")):
        if f.name.startswith("_"):
            continue
        sym = f.stem
        rows = np.genfromtxt(f, delimiter=",", names=True)
        rows = np.atleast_1d(rows)
        if len(rows) < 120:
            continue
        t = rows["t"].astype(np.int64)
        # Normalize the Binance millisecond/microsecond boundary explicitly.
        t = np.where(t > D.MICROSECOND_THRESHOLD, t // 1000, t)
        ds = np.array([dt.datetime.fromtimestamp(
            x / 1000, dt.timezone.utc).date().isoformat() for x in t])
        order = np.argsort(ds)
        ds = ds[order]
        if len(set(ds)) != len(ds):
            keep = np.r_[True, ds[1:] != ds[:-1]]
            ds = ds[keep]
            rows = rows[order][keep]
        else:
            rows = rows[order]
        months = index.get(sym, [])
        if not months:
            continue
        # Index endpoint is authoritative. CSV endpoint alone could be truncation.
        endpoint = max(months)
        delisted = endpoint < TEST_END
        if delisted and ds[-1][:7] != endpoint:
            continue
        if not delisted and ds[-1] < "2026-10-01":
            continue
        if ANCHOR not in ds:
            continue
        series[sym] = {"date": ds, "c": rows["c"].astype(float),
                       "v": rows["v"].astype(float), "qv": rows["qv"].astype(float),
                       "pos": {d: i for i, d in enumerate(ds)}, "endpoint": endpoint,
                       "delisted": delisted}
        active = np.where((rows["v"] > 0) & (rows["qv"] > 0))[0]
        provenance[sym] = {"file": str(f.relative_to(D.HERE)),
                           "sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
                           "rows": int(len(ds)), "first": str(ds[0]), "last": str(ds[-1]),
                           "zero_volume_or_qv_rows": int(len(ds) - len(active)),
                           "last_active_day": str(ds[active[-1]]) if len(active) else None,
                           "index_endpoint": endpoint, "delisted": delisted,
                           "in_selection": sym in selection,
                           "selection_delist_month": selection.get(sym, {}).get("delist_month")}
    return series, provenance


def month_last_days(dates):
    return {m: max(d for d in dates if d.startswith(m))
            for m in sorted({d[:7] for d in dates})}


def ret(c, i, k):
    if i - k < 0 or c[i - k] <= 0 or c[i] <= 0:
        return None
    return float(c[i] / c[i - k] - 1)


def compute_factors(s, i):
    c, v, qv = s["c"], s["v"], s["qv"]
    r5, r30 = ret(c, i, 5), ret(c, i, 30)
    f = {"rev5": -r5 if r5 is not None else None,
         "mom30_rel": r30}
    if i >= 20:
        rs = [math.log(c[j] / c[j - 1]) for j in range(i - 19, i + 1)
              if c[j - 1] > 0 and c[j] > 0 and v[j] > 0 and v[j - 1] > 0
              and qv[j] > 0 and qv[j - 1] > 0]
        f["vol20"] = float(np.std(rs, ddof=1) * math.sqrt(365)) if len(rs) >= 15 else None
    else:
        f["vol20"] = None
    if i >= 29:
        v5, v30 = np.mean(v[i - 4:i + 1]), np.mean(v[i - 29:i + 1])
        adv = np.median(qv[i - 29:i + 1])
        f["volchg"] = float(v5 / v30) if v30 > 0 else None
        f["liquidity"] = float(-math.log10(adv)) if adv > 0 else None
        f["adv"] = float(adv)
    else:
        f["volchg"] = f["liquidity"] = f["adv"] = None
    return f


def spearman(x, y):
    if len(x) < 4:
        return float("nan")
    rx = np.argsort(np.argsort(x)).astype(float)
    ry = np.argsort(np.argsort(y)).astype(float)
    rx -= rx.mean(); ry -= ry.mean()
    den = math.sqrt(float(rx @ rx) * float(ry @ ry))
    return float(rx @ ry / den) if den > 0 else float("nan")


def nw_t(x, lag=3):
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 6:
        return float("nan")
    e = x - x.mean()
    s = float(e @ e) / n
    for L in range(1, min(lag, n - 1) + 1):
        s += 2 * (1 - L / (lag + 1)) * float(e[L:] @ e[:-L]) / n
    se = math.sqrt(s / n) if s > 0 else float("nan")
    return float(x.mean() / se) if se and se > 0 else float("nan")


def effective_n_nw(x, lag=3):
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 4:
        return float("nan")
    e = x - x.mean(); den = float(e @ e)
    if den == 0:
        return 1.0
    rho = sum(float(e[L:] @ e[:-L]) / den for L in range(1, min(lag, n - 1) + 1))
    return float(np.clip(n / max(1.0, 1 + 2 * rho), 1.0, n))


def bootstrap_ci(x, stat="mean", seed=SEED):
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) < 6:
        return [float("nan"), float("nan")]
    rng = np.random.default_rng(seed)
    n, block = len(x), 3
    starts = rng.integers(0, n, size=(5000, math.ceil(n / block)))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]) % n
    draws = x[idx.reshape(5000, -1)[:, :n]]
    vals = draws.mean(axis=1) if stat == "mean" else np.median(draws, axis=1)
    return [float(v) for v in np.quantile(vals, [0.025, 0.975])]


def summarize(rs, turns, months=None, annualize=True):
    rs = np.asarray(rs, dtype=float)
    turns = np.asarray(turns, dtype=float)
    mask = np.isfinite(rs) & np.isfinite(turns)
    rs, turns = rs[mask], turns[mask]
    if len(rs) < 6:
        return {"n": int(len(rs)), "note": "样本不足"}
    net = rs - turns * COST_BP / 1e4
    sd, sdn = rs.std(ddof=1), net.std(ddof=1)
    out = {"n": int(len(rs)), "mean_m": float(rs.mean()),
           "mean_ann": float(rs.mean() * 12) if annualize else None,
           "t_iid": float(rs.mean() / (sd / math.sqrt(len(rs)))) if sd > 0 else None,
           "t_nw": nw_t(rs), "ci95_mean_m_block_bootstrap": bootstrap_ci(rs),
           "effective_months_nw": effective_n_nw(rs),
           "avg_turnover": float(turns.mean()),
           "cost_drag_ann": float(turns.mean() * COST_BP / 1e4 * 12) if annualize else 0.0,
                 "net_mean_m": float(net.mean()),
                 "net_mean_ann": float(net.mean() * 12) if annualize else None,
           "net_t_iid": float(net.mean() / (sdn / math.sqrt(len(net)))) if sdn > 0 else None,
           "net_t_nw": nw_t(net),
           "net_ci95_mean_m_block_bootstrap": bootstrap_ci(net),
           "net_sharpe_ann": float(net.mean() / sdn * math.sqrt(12)) if sdn > 0 else None}
    if months is not None:
        out["months"] = [m for m, ok in zip(months, mask) if ok]
    return out


def ic_summary(values, months):
    out = {"series": [None if not np.isfinite(x) else float(x) for x in values],
           "months": [m for m, x in zip(months, values) if np.isfinite(x)]}
    a = np.asarray(values, dtype=float)
    if np.isfinite(a).sum() >= 6:
        a = a[np.isfinite(a)]
        out.update({"n": int(len(a)), "mean": float(a.mean()),
                    "t_iid": float(a.mean() / (a.std(ddof=1) / math.sqrt(len(a)))) if a.std(ddof=1) > 0 else None,
                    "t_nw": nw_t(a), "ci95_mean_block_bootstrap": bootstrap_ci(a),
                    "effective_months_nw": effective_n_nw(a),
                    "pos_share": float((a > 0).mean()),
                    "min": float(a.min()), "max": float(a.max())})
    else:
        out.update({"n": int(np.isfinite(a).sum()), "mean": None, "t_nw": None})
    return out


def bh(pvalues):
    p = np.asarray(pvalues, dtype=float)
    q = np.full(len(p), np.nan)
    ok = np.isfinite(p)
    if not ok.any():
        return q
    ids = np.where(ok)[0]
    order = ids[np.argsort(p[ids])]
    ranked = p[order] * len(order) / np.arange(1, len(order) + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    q[order] = np.minimum(ranked, 1.0)
    return q


def effective_tests(corr):
    if corr is None or not np.isfinite(corr).all():
        return None
    vals = np.linalg.eigvalsh(corr)
    vals = np.maximum(vals, 0)
    return float(vals.sum() ** 2 / (vals @ vals)) if (vals @ vals) > 0 else None


def main():
    series, provenance = load_panel()
    if len(series) < 12:
        raise RuntimeError(f"真实可用固定池仅 {len(series)} 个，少于 12，停止")
    dates = sorted({d for s in series.values() for d in s["date"]})
    ml = month_last_days(dates)
    hold_months = sorted(m for m in ml if TEST_START <= m <= TEST_END)
    def previous_month(m):
        y, mo = map(int, m.split("-"))
        return f"{y - 1:04d}-12" if mo == 1 else f"{y:04d}-{mo - 1:02d}"
    signal_months = [previous_month(m) for m in hold_months]
    snaps = []
    for sm, hm in zip(signal_months, hold_months):
        sd = ml[sm]
        rows = []
        for sym, s in series.items():
            p = s["pos"].get(sd)
            if p is None or p < 60 or s["endpoint"] < sm:
                continue
            # Zero-volume/zero-quote bars are stale placeholders, not trades.
            # Use the last real trade no more than 7 calendar days old.
            active = [i for i in range(p, max(-1, p - 8), -1)
                      if s["v"][i] > 0 and s["qv"][i] > 0]
            if not active:
                continue
            p = active[0]
            f = compute_factors(s, p)
            if f["liquidity"] is None:
                continue
            rows.append({"sym": sym, "f": f, "signal_date_used": str(s["date"][p]),
                         "signal_gap_days": (dt.date.fromisoformat(sd) - dt.date.fromisoformat(s["date"][p])).days})
        finite = [r["f"]["mom30_rel"] for r in rows if r["f"]["mom30_rel"] is not None]
        center = float(np.mean(finite)) if finite else 0.0
        for r in rows:
            x = r["f"]["mom30_rel"]
            r["f"]["mom30_rel"] = x - center if x is not None else None
        if len(rows) < 12:
            continue
        order = np.argsort([r["f"]["adv"] for r in rows])
        k = len(rows) // 3
        for rank, j in enumerate(order):
            rows[j]["liq"] = "LOW" if rank < k else ("HIGH" if rank >= len(rows) - k else "MID")
        shortable = set(order[-max(1, len(rows) // 2):])
        for j, r in enumerate(rows):
            r["shortable"] = j in shortable
            r["delisted_in_hold"] = series[r["sym"]]["delisted"] and series[r["sym"]]["endpoint"] == hm
        snaps.append({"sm": sm, "sd": sd, "hm": hm, "rows": rows})

    def month_ret(sym, sd, hm, shock):
        s = series[sym]
        p0 = s["pos"].get(sd)
        if p0 is None:
            return None
        idx = [i for i, d in enumerate(s["date"])
               if d[:7] == hm and d > sd and s["v"][i] > 0 and s["qv"][i] > 0]
        if not idx:
            return None
        r = float(s["c"][idx[-1]] / s["c"][p0] - 1)
        death = s["delisted"] and s["endpoint"] == hm
        # For live contracts require a real trade in the final 7 calendar days;
        # otherwise this is a data gap/inactivity, not a measured return.
        y, m = map(int, hm.split("-"))
        month_end = dt.date(y, m, calendar.monthrange(y, m)[1])
        if not death and (month_end - dt.date.fromisoformat(s["date"][idx[-1]])).days > 7:
            return None
        return (1 + r) * (1 + shock) - 1 if death else r

    rets = {scen: {s["hm"]: {r["sym"]: month_ret(r["sym"], r["signal_date_used"], s["hm"], shock)
                             for r in s["rows"]} for s in snaps}
            for scen, shock in SCEN.items()}

    def get_rows(s, factor, liq):
        return [r for r in s["rows"] if (liq is None or r["liq"] == liq)
                and r["f"].get(factor) is not None]

    def ic_values(factor, liq, scen, anchor=False):
        vals, ms = [], []
        for s in snaps:
            rows = get_rows(s, factor, liq)
            if anchor:
                rows = [r for r in rows if r["anchor_liq"] == liq]
            if len(rows) < MIN_ROWS:
                continue
            x, y = [], []
            for r in rows:
                v = rets[scen][s["hm"]].get(r["sym"])
                if v is not None and np.isfinite(v):
                    x.append(r["f"][factor]); y.append(v)
            if len(x) >= MIN_ROWS:
                vals.append(spearman(np.asarray(x), np.asarray(y))); ms.append(s["hm"])
        return vals, ms

    def book_values(factor, liq, scen, book):
        prev = {}; rs, turns, ms = [], [], []
        for s in snaps:
            rows = get_rows(s, factor, liq)
            if len(rows) < MIN_ROWS:
                continue
            vals = np.array([r["f"][factor] for r in rows])
            o = np.argsort(vals); k = max(1, len(rows) // 3)
            top = [rows[j]["sym"] for j in o[-k:]]
            bot = [rows[j]["sym"] for j in o[:k]]
            if book == "feas":
                ok = {r["sym"] for r in rows if r["shortable"]}
                bot = [x for x in bot if x in ok]
            g = rets[scen][s["hm"]]
            def clean(names):
                return [g[x] for x in names if g.get(x) is not None and np.isfinite(g[x])]
            lr, sr = clean(top), clean(bot)
            if not lr or (book in ("ls", "feas") and not sr):
                rs.append(float("nan")); turns.append(float("nan")); ms.append(s["hm"])
                continue
            if book == "long_abs":
                value = float(np.mean(lr)); longs, shorts = top, []
            elif book == "long_exc":
                ar = clean([r["sym"] for r in rows])
                if not ar:
                    rs.append(float("nan")); turns.append(float("nan")); ms.append(s["hm"])
                    continue
                value = float(np.mean(lr) - np.mean(ar)); longs, shorts = top, []
            else:
                value = float(np.mean(lr) - np.mean(sr)); longs, shorts = top, bot
            current = {x: (1 / len(longs), 1) for x in longs}
            current.update({x: (-1 / len(shorts), -1) for x in shorts} if shorts else {})
            keys = set(current) | set(prev)
            turnover = sum(abs(current.get(x, (0, 0))[0] - prev.get(x, (0, 0))[0]) for x in keys)
            prev = current
            rs.append(value); turns.append(turnover); ms.append(s["hm"])
        return summarize(rs, turns, ms)

    cells = []
    for scen in SCEN:
        for factor in FACTORS:
            for liq in TIERS:
                icv, icm = ic_values(factor, liq, scen)
                cell = {"scenario": scen, "factor": factor, "liq": liq,
                        "ic": ic_summary(icv, icm)}
                for book in ("ls", "feas", "long_exc", "long_abs"):
                    cell[book] = book_values(factor, liq, scen, book)
                    cell[book]["cost_bp_one_way"] = COST_BP
                    net = cell[book]
                    if net["n"] >= 6:
                        net["net16_mean_ann"] = net["mean_ann"] - 2 * net["cost_drag_ann"]
                cells.append(cell)
                print(scen, factor, liq, "IC", cell["ic"].get("mean"),
                      "LSnet", cell["ls"].get("net_mean_ann"),
                      "feasNet", cell["feas"].get("net_mean_ann"))

    # H9-01 paired contrast on the pre-registered short-reversal factor.
    low, lm = ic_values("rev5", "LOW", "neu20")
    high, hm = ic_values("rev5", "HIGH", "neu20")
    low_map, high_map = dict(zip(lm, low)), dict(zip(hm, high))
    paired_months = sorted(set(low_map) & set(high_map))
    paired = np.array([low_map[m] - high_map[m] for m in paired_months])
    h9 = {"factor": "rev5", "contrast": "LOW_IC_minus_HIGH_IC",
          "months": paired_months, "differences": [None if not np.isfinite(x) else float(x) for x in paired],
          "low_mean_ic": ic_summary(low, lm), "high_mean_ic": ic_summary(high, hm),
          "difference": summarize(paired, np.zeros(len(paired)), paired_months, annualize=False),
          "direction_opposite": bool(np.mean(low) < 0 < np.mean(high) or np.mean(low) > 0 > np.mean(high)),
          "interpretation_rule": "反转因子 IC < 0 表示该层呈正向动量；LOW IC > 0 且 HIGH IC < 0 才支持异号断言"}
    if np.isfinite(paired).sum() >= 6:
        h9["difference"]["mean_t_nw"] = nw_t(paired)
        h9["difference"]["ci95_mean_m_block_bootstrap"] = bootstrap_ci(paired)
    # High-liquidity direct momentum is a secondary descriptive check.
    hp, hpm = ic_values("mom30_rel", "HIGH", "neu20")
    h9["high_mom30_ic"] = ic_summary(hp, hpm)

    # Average cross-asset daily-return correlation. Every pair uses its own
    # overlapping observations (minimum 100); no survivor-only complete case.
    daily = {}
    for sym, s in series.items():
        d, r = [], []
        for i in range(1, len(s["date"])):
            day = s["date"][i]
            if (TEST_START <= day[:7] <= TEST_END and s["c"][i - 1] > 0
                    and s["v"][i] > 0 and s["qv"][i] > 0
                    and s["v"][i - 1] > 0 and s["qv"][i - 1] > 0):
                d.append(day); r.append(math.log(s["c"][i] / s["c"][i - 1]))
        daily[sym] = dict(zip(d, r))
    pair_corrs, pair_overlaps = [], []
    syms = sorted(daily)
    for i, a in enumerate(syms):
        for b in syms[i + 1:]:
            common = sorted(set(daily[a]) & set(daily[b]))
            if len(common) < 100:
                continue
            x = np.array([daily[a][d] for d in common])
            y = np.array([daily[b][d] for d in common])
            if x.std() > 0 and y.std() > 0:
                pair_corrs.append(float(np.corrcoef(x, y)[0, 1])); pair_overlaps.append(len(common))
    avg_asset_corr = float(np.mean(pair_corrs)) if pair_corrs else None
    n_eff_assets = float(len(syms) / (1 + (len(syms) - 1) * avg_asset_corr)) if avg_asset_corr is not None and avg_asset_corr > -1 / (len(syms) - 1) else None
    asset_rows = [{"scope": "daily_log_returns_2023-07_to_2026-10", "n_assets": len(syms),
                   "n_pairs": len(pair_corrs), "min_pair_overlap": 100,
                   "median_pair_overlap": float(np.median(pair_overlaps)) if pair_overlaps else None,
                   "avg_pairwise_corr": avg_asset_corr,
                   "effective_independent_assets_equicorr": n_eff_assets,
                   "formula": "n / (1 + (n-1)*mean_pairwise_corr)"}]
    factor_ic_map = {}
    for factor in FACTORS:
        for liq in TIERS:
            v, m = ic_values(factor, liq, "neu20")
            factor_ic_map[f"{factor}|{liq}"] = dict(zip(m, v))
    common_months = sorted(set.intersection(*[set(x) for x in factor_ic_map.values()]))
    names = list(factor_ic_map)
    mat = np.array([[factor_ic_map[n].get(m, np.nan) for m in common_months] for n in names]).T
    factor_corr = None
    if len(common_months) >= 6 and np.isfinite(mat).all():
        factor_corr = np.corrcoef(mat.T)
    dependence = {
        "cross_asset_daily": asset_rows,
        "avg_cross_asset_return_corr": avg_asset_corr,
        "mean_effective_independent_assets": n_eff_assets,
        "nominal_assets_note": "横截面宽度不是独立样本数；用日收益两两相关与等相关近似报告有效资产数，不对缺失月插值",
        "factor_ic_corr_months": common_months, "factor_ic_corr_names": names,
        "factor_ic_corr_matrix": factor_corr.tolist() if factor_corr is not None else None,
        "avg_factor_ic_corr": float((factor_corr.sum() - len(names)) / (len(names) * (len(names) - 1))) if factor_corr is not None else None,
        "mean_abs_factor_ic_corr": float(np.mean(np.abs(factor_corr[np.triu_indices(len(names), 1)]))) if factor_corr is not None else None,
        "effective_independent_factor_tests": effective_tests(factor_corr),
        "factor_test_note": "N_eff=(sum eigenvalue)^2/sum eigenvalue^2；15 个预注册 factor×tier IC 检验，不是 15 个独立检验",
    }

    # BH over the 15 neutral-scenario primary IC tests; descriptive only because
    # all five factors are correlated and the cache is a non-random subset.
    pvals = [2 * (1 - 0.5 * (1 + math.erf(abs(c["ic"]["t_nw"] / math.sqrt(2)))))
             if c["ic"].get("t_nw") is not None else np.nan for c in cells if c["scenario"] == "neu20"]
    qvals = bh(pvals)
    primary = []
    j = 0
    for c in cells:
        if c["scenario"] == "neu20":
            c["ic"]["p_two_sided_nw_approx"] = pvals[j]
            c["ic"]["q_bh_15"] = qvals[j]
            primary.append({"factor": c["factor"], "liq": c["liq"],
                            "ic": c["ic"].get("mean"), "p_nw_approx": pvals[j], "q_bh_15": qvals[j]})
            j += 1

    # Retrospective survivor comparison is diagnostic only; never used to build pool.
    survivor_diff = []
    for factor in FACTORS:
        for liq in TIERS:
            allv, allm = ic_values(factor, liq, "neu20")
            sm = {s["hm"]: s for s in snaps}
            kept = []
            for s in snaps:
                rows = [r for r in get_rows(s, factor, liq) if not series[r["sym"]]["delisted"]]
                if len(rows) < MIN_ROWS:
                    continue
                x, y = [], []
                for r in rows:
                    v = rets["neu20"][s["hm"]].get(r["sym"])
                    if v is not None:
                        x.append(r["f"][factor]); y.append(v)
                if len(x) >= MIN_ROWS:
                    kept.append(spearman(np.asarray(x), np.asarray(y)))
            survivor_diff.append({"factor": factor, "liq": liq,
                                  "ic_all": float(np.mean(allv)) if allv else None,
                                  "ic_survivors": float(np.mean(kept)) if kept else None})

    width = [{"month": s["hm"], "n": len(s["rows"]),
              "n_low": sum(r["liq"] == "LOW" for r in s["rows"]),
              "n_mid": sum(r["liq"] == "MID" for r in s["rows"]),
              "n_high": sum(r["liq"] == "HIGH" for r in s["rows"]),
              "n_delisted_in_hold": sum(r["delisted_in_hold"] for r in s["rows"]),
              "max_signal_gap_days": max(r["signal_gap_days"] for r in s["rows"]),
              "n_signal_gap_gt0": sum(r["signal_gap_days"] > 0 for r in s["rows"])} for s in snaps]
    out = {
        "meta": {"sprint": 9, "agent": "A06", "hypothesis": "H9-01",
                 "panel_symbols": len(series), "panel_days": len(dates),
                 "panel_first": dates[0], "panel_last": dates[-1],
                 "anchor_signal_date": ANCHOR, "test_first": hold_months[0],
                 "test_last": hold_months[-1], "n_signal_months": len(snaps),
                 "pool": "2023-06-30 已有缓存且满足60日热身的真实固定子集；之后不新增",
                 "universe_claim_tested": len(series) >= 100,
                 "limitation": "缓存子集非随机、按字母序覆盖不完整；不能外推至注册表100+全宇宙",
                 "factors": FACTORS, "tiers": TIERS, "cost_bp_one_way": COST_BP,
                 "cost_sensitivity_bp_one_way": 16, "delisting_scenarios": SCEN,
                 "short_rule": "信号月ADV前50%为做空代理；非真实借币可得性",
                 "missing_data_rule": "不插值；月末缺数据且月索引仍存续者排除该月收益",
                 "stale_bar_rule": "零成交量或零成交额视为陈旧占位；信号与月末取7日内最后真实成交收盘，超限剔除",
                 "screen_anchor_symbols": len(json.loads((CACHE / "_screen_2023_06.json").read_text(encoding="utf-8"))),
                 "provenance": provenance},
        "cross_section_width": width,
        "delisted_symbols": [{"symbol": sym, "last_month": s["endpoint"]}
                             for sym, s in series.items() if s["delisted"]],
        "cells": cells, "H9_01": h9, "dependence": dependence,
        "multiple_testing": {"method": "Benjamini-Hochberg, 15 primary neutral IC tests",
                             "tests": primary, "survivors_q_lt_0.05": int(np.nansum(qvals < 0.05)),
                             "warning": "相关试验的BH为描述性；有效独立检验数见dependence"},
        "survivor_difference_diagnostic": survivor_diff,
    }
    D._atomic_write(OUT / "xsec_factors.json", json.dumps(
        out, ensure_ascii=False, indent=1, default=str, allow_nan=False).encode())
    print("写入", OUT / "xsec_factors.json")
    print("H9-01", json.dumps(h9, ensure_ascii=False, default=str))
    return out


if __name__ == "__main__":
    main()
