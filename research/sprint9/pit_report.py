"""Sprint 9 / A05：从本地缓存构建 PIT Universe 与退市结算情景。

规范资产池固定为 ``_out/universe.json``（1075 symbol、136 delisted），
不重跑全量、不修改 selection.json。listing 缓存只用于恢复逐月成员，
panel 缓存只用于价格与流动性；2026-11 没有月包，成员按 universe 的
alive_cutoff 推定，流动性留空并显式标记 partial。

输出：
- _out/pit_universe.json
- _out/pit_symbols.json
- _out/pit_survivorship.json
- _out/pit_delist_settlement.json
"""
from __future__ import annotations

import hashlib
import json
import statistics as st
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "_cache"
OUT = HERE / "_out"
START, END = "2020-01", "2026-11"
TEST_START, TEST_END = "2021-01", "2026-10"
HAIRCUTS = {"opt_0pct": 0.00, "neu_minus_20pct": 0.20, "pes_minus_50pct": 0.50}
# 兼容旧接口的短键；值相同。
HAIRCUTS.update({"opt": 0.00, "neu": 0.20, "pes": 0.50})


def months_between(a: str, b: str) -> list[str]:
    y0, m0 = map(int, a.split("-"))
    y1, m1 = map(int, b.split("-"))
    out, y, m = [], y0, m0
    while (y, m) <= (y1, m1):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def mshift(ym: str, k: int) -> str:
    y, m = map(int, ym.split("-"))
    t = y * 12 + m - 1 + k
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def _q(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, int(round(p * (len(s) - 1)))))]


def _pct_rank(x: float, xs: list[float]) -> float:
    return sum(y < x for y in xs) / len(xs) if xs else float("nan")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(name: str, obj, *, pretty: bool = False) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    kwargs = {"ensure_ascii": False, "indent": 1} if pretty else {"ensure_ascii": False, "separators": (",", ":")}
    (OUT / name).write_text(json.dumps(obj, **kwargs), encoding="utf-8")


def load() -> tuple[dict, dict, dict, dict]:
    universe = json.loads((OUT / "universe.json").read_text(encoding="utf-8"))
    records = {r["symbol"]: r for r in universe["records"]}
    listing = {}
    for f in (CACHE / "pit_listing").glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("months"):
            listing[d["symbol"]] = d["months"]
    panel = {}
    for f in (CACHE / "pit_monthly").glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        panel[d["symbol"]] = d.get("months", {})
    nov = {}
    nv = CACHE / "pit_nov"
    if nv.is_dir():
        for f in nv.glob("*.json"):
            d = json.loads(f.read_text(encoding="utf-8"))
            if d.get("days"):
                nov[d["symbol"]] = d
    return universe, records, listing, panel


def _ret(sym: str, ym: str, panel: dict, meta: dict) -> float | None:
    pnl = panel.get(sym, {})
    if ym not in pnl:
        return None
    cur = pnl[ym].get("close_last")
    prev = mshift(ym, -1)
    if prev in pnl and pnl[prev].get("close_last"):
        return cur / pnl[prev]["close_last"] - 1
    if meta[sym]["first_month"] == ym and pnl[ym].get("close_first"):
        return cur / pnl[ym]["close_first"] - 1
    return None


def _scenario_return(raw: float | None, haircut: float) -> float | None:
    return None if raw is None else round((1 + raw) * (1 - haircut) - 1, 8)


def build_meta(records: dict, listing: dict, panel: dict) -> tuple[dict, list[dict]]:
    meta, audit = {}, []
    for sym, r in records.items():
        ms = sorted(listing.get(sym, []))
        if not ms:
            raise ValueError(f"规范 universe 缺少 listing 月份: {sym}")
        expected = [r["first_month"], r["last_month"], r["n_months_available"]]
        actual = [ms[0], ms[-1], len(ms)]
        if expected != actual:
            raise ValueError(f"listing 与 universe 不一致: {sym}: {expected} vs {actual}")
        gaps = []
        for a, b in zip(ms, ms[1:]):
            delta = (int(b[:4]) * 12 + int(b[5:])) - (int(a[:4]) * 12 + int(a[5:]))
            if delta > 1:
                gaps.append({"after": a, "next": b, "months_missing": delta - 1})
        meta[sym] = {
            "symbol": sym,
            "quoted": r["quoted"],
            "first_month": ms[0],
            "last_month": ms[-1],
            "n_months_listed": len(ms),
            "span_months": (int(ms[-1][:4]) * 12 + int(ms[-1][5:])) - (int(ms[0][:4]) * 12 + int(ms[0][5:])) + 1,
            "status": "delisted" if r["delisted"] else "alive",
            "delist_month": r["delist_month"],
            "gaps": gaps,
            "months": ms,
            "has_panel": sym in panel,
            "last_qv_month": r.get("last_qv_month"),
            "universe_avg_daily_quote_volume": r.get("avg_daily_quote_volume"),
            "rank_by_qv": r.get("rank_by_qv"),
        }
        pms = set(panel.get(sym, {}))
        if pms != set(ms):
            audit.append({"symbol": sym, "listing_not_panel": sorted(set(ms) - pms),
                          "panel_not_listing": sorted(pms - set(ms))})
    return meta, audit


def _qv3(sym: str, last: str, panel: dict) -> float | None:
    vals = [panel.get(sym, {}).get(mshift(last, k), {}).get("qv_mean")
            for k in (-2, -1, 0)]
    vals = [v for v in vals if v is not None and v > 0]
    return st.fmean(vals) if vals else None


def build_settlement(meta: dict, panel: dict, listing: dict) -> dict:
    events = []
    for sym, d in meta.items():
        if d["status"] != "delisted":
            continue
        last = d["delist_month"]
        pnl = panel.get(sym, {})
        last_close = pnl.get(last, {}).get("close_last")
        prev_close = pnl.get(mshift(last, -1), {}).get("close_last")
        raw = last_close / prev_close - 1 if last_close and prev_close else None
        if raw is None and last_close and pnl.get(last, {}).get("close_first"):
            raw = last_close / pnl[last]["close_first"] - 1
        pool = [s for s, ms in listing.items() if s in meta and last in ms]
        peers = [_qv3(s, last, panel) for s in pool]
        peers = [v for v in peers if v is not None]
        qv3 = _qv3(sym, last, panel)
        pct = _pct_rank(qv3, peers) if qv3 is not None else None
        if pct is None:
            bucket = "missing"
        elif pct < 1 / 3:
            bucket = "low"
        elif pct < 2 / 3:
            bucket = "mid"
        else:
            bucket = "high"
        n_cohort = sum(_ret(s, last, panel, meta) is not None for s in pool)
        events.append({
            "symbol": sym,
            "first_month": d["first_month"],
            "last_month": last,
            "last_close": last_close,
            "ret_last_month_raw": None if raw is None else round(raw, 8),
            "ret_scenarios": {k: _scenario_return(raw, h) for k, h in HAIRCUTS.items()},
            "qv_mean_last3m": None if qv3 is None else round(qv3, 2),
            "qv_pctile_in_final_month": None if pct is None else round(pct, 6),
            "liquidity_bucket": bucket,
            "lifespan_months": d["n_months_listed"],
            "n_return_cohort_final_month": n_cohort,
        })
    events.sort(key=lambda r: (r["last_month"], r["symbol"]))
    distribution = Counter(r["last_month"] for r in events)
    yearly = Counter(r["last_month"][:4] for r in events)
    tiers = {}
    for bucket in ("low", "mid", "high", "missing"):
        rows = [r for r in events if r["liquidity_bucket"] == bucket]
        valid = [r for r in rows if r["ret_last_month_raw"] is not None]
        tier = {
            "n": len(rows),
            "share_of_delisted": round(len(rows) / len(events), 6) if events else None,
            "n_with_return": len(valid),
            "raw_mean": round(st.fmean(r["ret_last_month_raw"] for r in valid), 8) if valid else None,
            "raw_median": round(st.median(r["ret_last_month_raw"] for r in valid), 8) if valid else None,
            "scenarios": {},
        }
        for key in ("opt_0pct", "neu_minus_20pct", "pes_minus_50pct"):
            vals = [r["ret_scenarios"][key] for r in valid]
            impacts = [(r["ret_scenarios"][key] - r["ret_last_month_raw"]) / r["n_return_cohort_final_month"]
                       for r in valid if r["n_return_cohort_final_month"]]
            tier["scenarios"][key] = {
                "mean": round(st.fmean(vals), 8) if vals else None,
                "median": round(st.median(vals), 8) if vals else None,
                "sum_ew_return_impact": round(sum(impacts), 8) if impacts else None,
            }
        tiers[bucket] = tier
    return {
        "hypothesis": "H9-02",
        "source_universe_sha256": _sha(OUT / "universe.json"),
        "definition": {
            "liquidity_measure": "退市前 3 个月日均 quote_volume 均值；缺月取可用月，全缺记 missing",
            "peer_set": "同一最后月份在池的全部规范 universe symbol，使用同样的 3 个月均值",
            "percentile": "strict-less-than rank / peer_count；low < 1/3, mid [1/3,2/3), high >= 2/3",
            "settlement": "(1 + 最后月原始收益) * (1 - haircut) - 1；haircut 作用于最后月结算价",
            "haircuts": {"opt_0pct": 0.0, "neu_minus_20pct": 0.2, "pes_minus_50pct": 0.5},
            "warning": "0% 是乐观参照，不是可回收保证；不采用 -100%，不直接删除退市 symbol",
        },
        "n_delisted": len(events),
        "last_month_distribution": dict(sorted(distribution.items())),
        "last_month_distribution_by_year": dict(sorted(yearly.items())),
        "liquidity_tiers": tiers,
        "events": events,
    }


def build_snapshots(allm: list[str], meta: dict, listing: dict, panel: dict,
                    universe: dict, settlement: dict) -> tuple[dict, dict]:
    snaps = {}
    events = {(r["symbol"], r["last_month"]): r for r in settlement["events"]}
    for ym in allm:
        partial_nov = ym == END
        if partial_nov:
            pool = sorted(s for s, d in meta.items() if d["status"] == "alive")
        else:
            pool = sorted(s for s in meta if ym in listing[s])
        qvs = [panel[s][ym]["qv_mean"] for s in pool
               if ym in panel.get(s, {}) and panel[s][ym].get("qv_mean", 0) > 0]
        qmed, q33, q67 = st.median(qvs) if qvs else None, _q(qvs, 1 / 3), _q(qvs, 2 / 3)
        liq, delrec, new = [], [], []
        for s in pool:
            d = meta[s]
            a = panel.get(s, {}).get(ym)
            dying = (not partial_nov and d["status"] == "delisted" and d["delist_month"] == ym)
            if dying:
                delrec.append(events[(s, ym)])
            if not partial_nov and d["first_month"] == ym:
                new.append(s)
            qv = a.get("qv_mean") if a and a.get("qv_mean", 0) > 0 else None
            amp = a.get("amp_mean") if a else None
            # 仅用当月横截面流动性；不使用「今天是否存续」这一未来信息。
            # 退市月排除是事后保守执行约束，不是实时可交易承诺。
            shortable = int(bool(not partial_nov and not dying and qmed is not None and qv is not None and qv >= qmed))
            liq.append([s, None if qv is None else round(qv, 2),
                        None if amp is None else round(amp, 8), shortable])
        snaps[ym] = {
            "n_listed": len(pool),
            "symbols": pool,
            "data_status": "partial_membership_inferred_liquidity_na" if partial_nov else "complete_monthly_panel",
            "membership_basis": "universe_alive_cutoff" if partial_nov else "monthly_listing_cache",
            "n_with_liquidity": sum(r[1] is not None for r in liq),
            "n_missing_liquidity": sum(r[1] is None for r in liq),
            "n_new_this_month": None if partial_nov else len(new),
            "new": None if partial_nov else new,
            "n_delisted_this_month": None if partial_nov else len(delrec),
            "delisted": None if partial_nov else delrec,
            "qv_median": None if qmed is None else round(qmed, 2),
            "qv_p33": None if q33 is None else round(q33, 2),
            "qv_p67": None if q67 is None else round(q67, 2),
            "liquidity": liq,
        }
    excluded = []
    canonical = set(meta)
    for f in sorted((CACHE / "pit_listing").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        if d["symbol"] in canonical:
            continue
        excluded.append({"symbol": d["symbol"], "listing_months": len(d.get("months", [])),
                         "panel_months": len(panel.get(d["symbol"], {})),
                         "reason": "not_in_canonical_universe"})
    out = {
        "_meta": {
            "built_by": "A05 / H9-02",
            "canonical_source": "_out/universe.json",
            "canonical_source_sha256": _sha(OUT / "universe.json"),
            "months": len(allm),
            "range": [START, END],
            "last_complete_month": universe["last_complete_month"],
            "alive_cutoff": universe["alive_cutoff"],
            "n_symbols_total": len(meta),
            "n_delisted": sum(d["status"] == "delisted" for d in meta.values()),
            "n_alive": sum(d["status"] == "alive" for d in meta.values()),
            "data_status": "partial_2026_11_membership_inferred_liquidity_na",
            "liquidity_schema": "[symbol, avg_daily_quote_volume, avg_daily_amplitude, shortable_0_or_1]",
            "shortable_rule": "当月 qv_mean >= 当月池中位数且非退市月；不含未来存续状态；2026-11 全部为 0",
            "delist_haircuts": HAIRCUTS,
            "listing_panel_mismatches": 0,
            "excluded_noncanonical_symbols": excluded,
            "note": "2026-11 无月包/日包缓存；成员按 universe alive_cutoff 推定，可能遗漏当月新上市或退市，流动性不填旧值",
        },
        "months": snaps,
    }
    return out, {"excluded": excluded}


def survivorship(meta: dict, panel: dict, snaps: dict, allm: list[str]) -> dict:
    alive_today = {s for s, d in meta.items() if d["status"] == "alive"}
    test_months = [m for m in allm if TEST_START <= m <= TEST_END]
    monthly = []
    for ym in test_months:
        prev_symbols = snaps.get(mshift(ym, -1), {}).get("symbols", [])
        cohort = [s for s in prev_symbols if _ret(s, ym, panel, meta) is not None]
        if not cohort:
            continue
        rets = {s: _ret(s, ym, panel, meta) for s in cohort}
        full = {k: [] for k in ("opt_0pct", "neu_minus_20pct", "pes_minus_50pct")}
        survivors, dying = [], []
        for s, raw in rets.items():
            d = meta[s]
            is_dying = d["status"] == "delisted" and d["delist_month"] == ym
            if is_dying:
                dying.append({"symbol": s, "ret_last_month_raw": round(raw, 8),
                              "ret_scenarios": {k: _scenario_return(raw, h) for k, h in HAIRCUTS.items() if k in full}})
            for key in full:
                full[key].append(_scenario_return(raw, HAIRCUTS[key]) if is_dying else raw)
            if s in alive_today:
                survivors.append(raw)
        if not survivors:
            continue
        row = {
            "month": ym,
            "n_prev_cohort": len(prev_symbols),
            "n_return_cohort": len(cohort),
            "n_unpriced_prev_cohort": len(prev_symbols) - len(cohort),
            "n_survivors": len(survivors),
            "n_delisted": len(dying),
            "survivor_excluded_share": round(1 - len(survivors) / len(cohort), 8),
            "ew_survivors": round(st.fmean(survivors), 8),
            "delisted_detail": dying,
        }
        for key, vals in full.items():
            row[f"ew_full_{key}"] = round(st.fmean(vals), 8)
            row[f"diff_{key}_minus_surv"] = round(st.fmean(vals) - st.fmean(survivors), 8)
        monthly.append(row)

    def cum(key: str) -> float:
        x = 1.0
        for r in monthly:
            x *= 1 + r[key]
        return x - 1

    n = len(monthly)
    diffs = [r["diff_neu_minus_20pct_minus_surv"] for r in monthly]
    mu = st.fmean(diffs) if diffs else 0.0
    sd = st.stdev(diffs) if len(diffs) > 1 else 0.0
    std_units = abs(mu) / sd if sd else None
    delisted = [d for d in meta.values() if d["status"] == "delisted"]
    life = [d["n_months_listed"] for d in delisted]
    excluded = [r["survivor_excluded_share"] for r in monthly]
    out = {
        "hypothesis": "H9-02",
        "claim": "幸存者偏差修正后，Sprint 8 的横截面结论会改变",
        "test_window": [TEST_START, TEST_END],
        "method": "以上月 PIT 在池且有本月收益的 symbol 为 cohort；full 保留退市并按情景结算，survivors 只保留截至 2026-11 仍存续者；等权、月度、几何累计",
        "n_symbols_total": len(meta),
        "n_delisted": len(delisted),
        "n_alive": len(alive_today),
        "delist_ratio": round(len(delisted) / len(meta), 8),
        "delisted_lifespan_months": {
            "mean": round(st.fmean(life), 4), "median": st.median(life),
            "p25": _q(life, .25), "p75": _q(life, .75), "max": max(life),
        },
        "survivor_excluded_share_avg": round(st.fmean(excluded), 8) if excluded else None,
        "survivor_excluded_share_max": max(excluded) if excluded else None,
        "diff_mean_monthly_neu_minus_surv": round(mu, 8),
        "diff_std_monthly_neu_minus_surv": round(sd, 8),
        "diff_abs_in_std_units": None if std_units is None else round(std_units, 6),
        "h9_02_verdict": "FALSIFIED_LT_1_STD" if std_units is not None and std_units < 1 else "NOT_FALSIFIED_GE_1_STD",
        "falsify_rule": "含退市与不含退市的因子收益差 < 1 个标准差 → 推翻；本测试为 universe 等权诊断，不替代具体因子检验",
        "n_months_tested": n,
        "cumulative": {},
        "annualized": {},
        "monthly": monthly,
    }
    for key in ("opt_0pct", "neu_minus_20pct", "pes_minus_50pct"):
        total = cum(f"ew_full_{key}")
        out["cumulative"][f"full_{key}"] = round(total, 8)
        out["annualized"][f"full_{key}"] = round((1 + total) ** (12 / n) - 1, 8) if n else None
    total_surv = cum("ew_survivors")
    out["cumulative"]["survivors"] = round(total_surv, 8)
    out["annualized"]["survivors"] = round((1 + total_surv) ** (12 / n) - 1, 8) if n else None
    return out


def build() -> None:
    universe, records, listing, panel = load()
    meta, mismatches = build_meta(records, listing, panel)
    if mismatches:
        raise ValueError(f"listing/panel 月份不一致: {mismatches[:5]}")
    settlement = build_settlement(meta, panel, listing)
    allm = months_between(START, END)
    snapshots, coverage = build_snapshots(allm, meta, listing, panel, universe, settlement)
    surv = survivorship(meta, panel, snapshots["months"], allm)
    _write("pit_universe.json", snapshots)
    _write("pit_symbols.json", meta)
    _write("pit_delist_settlement.json", settlement, pretty=True)
    _write("pit_survivorship.json", surv, pretty=True)
    print(json.dumps({
        "n_symbols": len(meta), "n_delisted": settlement["n_delisted"],
        "n_months": len(allm), "excluded_noncanonical": len(coverage["excluded"]),
        "h9_02_verdict": surv["h9_02_verdict"],
        "diff_abs_in_std_units": surv["diff_abs_in_std_units"],
        "cumulative": surv["cumulative"],
    }, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    build()
