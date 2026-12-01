"""A01 缓存质量复扫：只读本地 zip/csv/json，不联网、不插值。"""
from __future__ import annotations

import calendar
import csv
import datetime as dt
import io
import json
import re
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
CACHE = HERE / "_cache"
OUT = HERE / "_out"
UTC = dt.timezone.utc
DAY_MS = 86_400_000
NAME_RE = re.compile(r"-1d-(\d{4}-\d{2})(?:-(\d{2}))?\.(?:zip|csv)$")


def date_from_ms(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, UTC).date().isoformat()


def month_from_ms(ms: int) -> str:
    return date_from_ms(ms)[:7]


def next_month(ym: str) -> str:
    y, m = map(int, ym.split("-"))
    return f"{y + (m == 12):04d}-{1 if m == 12 else m + 1:02d}"


def month_list(first: str, last: str) -> list[str]:
    out = []
    cur = first
    while cur <= last:
        out.append(cur)
        cur = next_month(cur)
    return out


def dates_between(first: str, last: str) -> list[str]:
    cur = dt.date.fromisoformat(first)
    end = dt.date.fromisoformat(last)
    out = []
    while cur <= end:
        out.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return out


def parse_csv_bytes(raw: bytes, source: str, errors: list[str]) -> list[dict]:
    rows = []
    for line_no, p in enumerate(csv.reader(io.StringIO(raw.decode("utf-8", errors="replace"))), 1):
        if not p:
            continue
        try:
            int(p[0])
        except (ValueError, IndexError):
            continue  # 表头
        try:
            if len(p) < 6:
                raise ValueError("少于6列")
            ts = int(p[0])
            if ts > 10**14:
                ts //= 1000
            o, h, l, c, v = map(float, p[1:6])
            taker = float(p[9]) if len(p) >= 10 else None
            rows.append({"ts": ts, "o": o, "h": h, "l": l, "c": c, "v": v,
                         "taker": taker, "source": source})
        except (ValueError, IndexError) as exc:
            errors.append({"source": source, "line": line_no, "error": str(exc)[:120]})
    return rows


def price_issues(rows: list[dict]) -> dict:
    return {
        "price_nonpositive": sum(1 for r in rows if min(r["o"], r["h"], r["l"], r["c"]) <= 0),
        "high_lt_low": sum(1 for r in rows if r["h"] < r["l"]),
        "high_lt_open_close": sum(1 for r in rows if r["h"] < max(r["o"], r["c"])),
        "low_gt_open_close": sum(1 for r in rows if r["l"] > min(r["o"], r["c"])),
        "volume_negative": sum(1 for r in rows if r["v"] < 0),
        "taker_negative": sum(1 for r in rows if r["taker"] is not None and r["taker"] < 0),
        "taker_gt_volume": sum(1 for r in rows if r["taker"] is not None and
                               r["taker"] > r["v"] * (1 + 1e-9) + 1e-12),
    }


def read_archive(path: Path) -> tuple[list[dict], list[str], list[str]]:
    rows, errors, members = [], [], []
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".csv")]
            members = names
            if not names:
                errors.append({"source": str(path), "error": "ZIP内无CSV"})
            for name in names:
                try:
                    rows.extend(parse_csv_bytes(z.read(name), f"{path}!{name}", errors))
                except Exception as exc:
                    errors.append({"source": f"{path}!{name}", "error": str(exc)[:160]})
    except Exception as exc:
        errors.append({"source": str(path), "error": str(exc)[:160]})
    return rows, errors, members


def scan_one(path: Path) -> dict:
    errors = []
    members = []
    if path.suffix.lower() == ".zip":
        rows, errors, members = read_archive(path)
        fmt = "zip"
    else:
        try:
            rows = parse_csv_bytes(path.read_bytes(), str(path), errors)
        except Exception as exc:
            rows = []
            errors.append({"source": str(path), "error": str(exc)[:160]})
        fmt = "csv"
    m = NAME_RE.search(path.name)
    return {"path": path, "format": fmt, "rows": rows, "errors": errors,
            "filename_month": m.group(1) if m else None,
            "filename_day": f"{m.group(1)}-{m.group(2)}" if m and m.group(2) else None,
            "zip_members": members}


def daily_record(source_dir: str, symbol: str, scans: list[dict], delisted: str | None,
                 asset_class: str | None) -> dict:
    errors = [e for s in scans for e in s["errors"]]
    rows = [r for s in scans for r in s["rows"]]
    rows.sort(key=lambda r: r["ts"])
    by_ts = {}
    seen_format_ts = set()
    dup = 0
    within_format_dup = 0
    for r in rows:
        if r["ts"] in by_ts:
            dup += 1
        else:
            by_ts[r["ts"]] = r
        fmt = "zip" if "!" in r["source"] else "csv"
        key = (fmt, r["ts"])
        if key in seen_format_ts:
            within_format_dup += 1
        seen_format_ts.add(key)
    cross_format_overlap = dup - within_format_dup
    uniq = [by_ts[t] for t in sorted(by_ts)]
    days = sorted({date_from_ms(r["ts"]) for r in uniq})
    first, last = (days[0], days[-1]) if days else (None, None)
    missing_days = dates_between(first, last) if first and last else []
    missing_days = [d for d in missing_days if d not in set(days)]
    runs = []
    for d in missing_days:
        if runs and dt.date.fromisoformat(d) - dt.date.fromisoformat(runs[-1]["to"]) == dt.timedelta(days=1):
            runs[-1]["to"] = d
            runs[-1]["days"] += 1
        else:
            runs.append({"from": d, "to": d, "days": 1})
    obs_months = sorted({d[:7] for d in days})
    expected_months = month_list(obs_months[0], obs_months[-1]) if obs_months else []
    missing_months = [m for m in expected_months if m not in obs_months]
    month_detail = {}
    for m in expected_months:
        ds = [d for d in days if d.startswith(m)]
        nd = calendar.monthrange(*map(int, m.split("-")))[1]
        month_detail[m] = {"rows": len(ds), "expected_days": nd,
                           "missing_days": nd - len(ds), "days": ds}
    bad_filename_months = []
    for s in scans:
        fm = s["filename_month"]
        if fm and s["rows"] and fm not in {month_from_ms(r["ts"]) for r in s["rows"]}:
            bad_filename_months.append({"file": str(s["path"].relative_to(CACHE)),
                                        "filename_month": fm,
                                        "observed_months": sorted({month_from_ms(r["ts"]) for r in s["rows"]})})
    counts = price_issues(uniq)
    anomaly_files = sum(bool(s["errors"]) for s in scans)
    rec = {
        "symbol": symbol,
        "source_directory": source_dir,
        "formats": sorted({s["format"] for s in scans}),
        "files": len(scans),
        "valid_files": len(scans) - anomaly_files,
        "files_with_read_or_parse_errors": anomaly_files,
        "raw_rows": len(rows),
        "unique_rows": len(uniq),
        "duplicate_timestamp_rows": dup,
        "duplicate_timestamp_rows_within_format": within_format_dup,
        "cross_format_overlap_rows": cross_format_overlap,
        "out_of_order_adjacent_rows": sum(1 for a, b in zip(rows, rows[1:]) if b["ts"] < a["ts"]),
        "parse_error_count": len(errors),
        "parse_errors": errors[:20],
        "months_with_data": len(obs_months),
        "months": month_detail,
        "missing_months_within_observed_span": missing_months,
        "first_day": first,
        "last_day": last,
        "missing_days_within_observed_span": len(missing_days),
        "gaps_over_3_days": sum(r["days"] > 3 for r in runs),
        "max_gap_days": max((r["days"] for r in runs), default=0),
        "gap_runs": runs,
        "delisted": bool(delisted),
        "delist_month": delisted,
        "asset_class": asset_class,
        "filename_month_mismatches": bad_filename_months,
        **counts,
    }
    rec["anomaly_count"] = (anomaly_files + len(errors) + within_format_dup +
                            sum(1 for a, b in zip(rows, rows[1:]) if b["ts"] < a["ts"]) +
                            sum(counts.values()) + len(bad_filename_months))
    return rec


def scan_daily() -> dict:
    universe_path = OUT / "universe.json"
    universe = json.loads(universe_path.read_text(encoding="utf-8")) if universe_path.is_file() else {"records": []}
    meta = {r["symbol"]: r for r in universe.get("records", [])}
    sources = {}
    records = []
    for dirname in ("daily", "xsec_daily"):
        base = CACHE / dirname
        paths = sorted([p for p in base.rglob("*") if p.is_file() and p.suffix.lower() in (".zip", ".csv")]) if base.is_dir() else []
        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = {ex.submit(scan_one, p): p for p in paths}
            scans = []
            for i, f in enumerate(as_completed(futs), 1):
                scans.append(f.result())
                if i % 5000 == 0:
                    print(f"[daily-scan] {dirname} {i}/{len(paths)}", flush=True)
        by_symbol = {}
        for s in scans:
            # daily/<symbol>/file; xsec_daily/<symbol>/file 或 xsec_daily/<symbol>.csv
            rel = s["path"].relative_to(base)
            if dirname == "xsec_daily" and rel.parts[0] == "raw":
                symbol = rel.parts[1]
            else:
                symbol = rel.parts[0] if len(rel.parts) > 1 else s["path"].stem
            by_symbol.setdefault(symbol, []).append(s)
        for symbol in sorted(by_symbol):
            ss = by_symbol[symbol]
            m = meta.get(symbol, {})
            rec = daily_record(base.relative_to(HERE).as_posix(), symbol, ss,
                               m.get("delist_month"), m.get("asset_class"))
            rec["symbol_kind"] = "settlement_residual" if "SETTLED" in symbol else "trading_symbol"
            records.append(rec)
        sources[dirname] = {
            "directory": base.relative_to(HERE).as_posix(),
            "files_zip": sum(s["format"] == "zip" for s in scans),
            "files_csv": sum(s["format"] == "csv" for s in scans),
            "files_total": len(scans),
            "files_with_read_or_parse_errors": sum(bool(s["errors"]) for s in scans),
            "parse_error_count": sum(len(s["errors"]) for s in scans),
            "raw_rows": sum(len(s["rows"]) for s in scans),
            "symbols": len(by_symbol),
            "trading_symbols": sum("SETTLED" not in s for s in by_symbol),
            "settlement_residual_symbols": sum("SETTLED" in s for s in by_symbol),
            "bytes": sum(s["path"].stat().st_size for s in scans),
        }
    # PIT 月度 JSON 是汇总元数据，不等同于原始日线；单独披露。
    pit = {}
    pit_errors = []
    for p in sorted((CACHE / "pit_monthly").glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            months = d.get("months", {})
            pit[p.stem] = {"months_available": len(months),
                           "first_month": min(months) if months else None,
                           "last_month": max(months) if months else None,
                           "ndays_sum": sum(int(v.get("ndays", 0)) for v in months.values()),
                           "empty": not months}
        except Exception as exc:
            pit_errors.append({"file": str(p), "error": str(exc)[:160]})
    pit_records = [r for r in records if r["unique_rows"] > 0 and r["symbol_kind"] == "trading_symbol"]
    selection_path = OUT / "selection.json"
    selected_symbols = set()
    if selection_path.is_file():
        selected_symbols = {r["symbol"] for r in json.loads(selection_path.read_text(encoding="utf-8")).get("symbols", [])}
    selected = [r for r in pit_records if r["symbol"] in selected_symbols]
    raw_symbols = {r["symbol"] for r in pit_records}
    universe_symbols = set(meta)
    tradable_universe_symbols = {s for s in universe_symbols if "SETTLED" not in s}
    summary = {
        "symbols_with_raw_daily_data": len(raw_symbols),
        "source_symbol_records": len(pit_records),
        "settlement_residual_symbols_excluded": sum(r["symbol_kind"] == "settlement_residual" for r in records),
        "symbols_in_universe_metadata": universe.get("n_total", len(meta)),
        "tradable_symbols_in_universe_metadata": len(tradable_universe_symbols),
        "settlement_residual_symbols_in_universe_metadata": len(universe_symbols - tradable_universe_symbols),
        "delisted_with_raw_daily_data": len({r["symbol"] for r in pit_records if r["delisted"]}),
        "tradable_universe_symbols_without_raw_cache": sorted(tradable_universe_symbols - raw_symbols),
        "raw_symbols_not_in_universe_metadata": sorted(raw_symbols - universe_symbols),
        "universe_symbols_without_raw_cache": sorted(universe_symbols - raw_symbols),
        "symbols_by_source": {d: len({r["symbol"] for r in pit_records if Path(r["source_directory"]).name == d}) for d in sources},
        "selected_universe_symbols": len(selected_symbols),
        "selected_symbols_with_raw_daily_data": len({r["symbol"] for r in selected}),
        "selected_symbols_by_source": {d: len({r["symbol"] for r in selected if Path(r["source_directory"]).name == d}) for d in sources},
        "selected_symbols_missing_raw_daily_data": sorted(selected_symbols - {r["symbol"] for r in selected}),
        "selected_delisted_with_raw_daily_data": len({r["symbol"] for r in selected if r["delisted"]}),
        "selected_symbols_with_internal_day_gaps": len({r["symbol"] for r in selected if r["missing_days_within_observed_span"] > 0}),
        "selected_missing_days_within_observed_span": sum(r["missing_days_within_observed_span"] for r in selected if Path(r["source_directory"]).name == "daily"),
        "raw_daily_rows": sum(r["raw_rows"] for r in records),
        "unique_daily_rows": sum(r["unique_rows"] for r in records),
        "unique_rows_prefer_daily_source_per_symbol": sum(r["unique_rows"] for r in pit_records if Path(r["source_directory"]).name == "daily"),
        "cross_format_overlap_rows": sum(r["cross_format_overlap_rows"] for r in records),
        "symbols_with_duplicate_cache_rows": sum(r["duplicate_timestamp_rows_within_format"] > 0 for r in records),
        "duplicate_cache_rows_within_format": sum(r["duplicate_timestamp_rows_within_format"] for r in records),
        "symbols_with_price_or_flow_anomalies": sum(any(r[k] for k in ("price_nonpositive", "high_lt_low", "high_lt_open_close", "low_gt_open_close", "volume_negative", "taker_negative", "taker_gt_volume")) for r in records),
        "price_or_flow_anomaly_rows": sum(sum(r[k] for k in ("price_nonpositive", "high_lt_low", "high_lt_open_close", "low_gt_open_close", "volume_negative", "taker_negative", "taker_gt_volume")) for r in records),
        "symbols_with_anomalies": sum(r["anomaly_count"] > 0 for r in records),
        "anomaly_count": sum(r["anomaly_count"] for r in records),
        "symbols_with_internal_day_gaps": sum(r["missing_days_within_observed_span"] > 0 for r in records),
        "missing_days_within_observed_span_total": sum(r["missing_days_within_observed_span"] for r in records),
        "pit_monthly_symbols": len(pit),
        "pit_monthly_empty": sum(v["empty"] for v in pit.values()),
        "pit_monthly_parse_errors": len(pit_errors),
    }
    return {
        "generated_at": dt.datetime.now(UTC).isoformat(),
        "generated_by": "agents/a01_quality_scan.py",
        "method": {"network_used": False, "interpolation_used": False,
                   "gap_definition": "缺失日仅统计每个 symbol 实际首日至实际末日之间；月缺口按首月/末月之间统计。不把缺文件、网络失败或未请求区间判为无成交。",
                   "duplicate_definition": "raw_rows 为文件行总数；unique_rows 按毫秒时间戳去重。CSV 与 ZIP 同时缓存同一月份属于跨格式重叠，单列 cross_format_overlap_rows，不计数据异常；同格式重复与严格时间倒序计入异常。",
                   "settlement_residual_definition": "symbol 含 SETTLED 的结算残留键保留在 records，但不计入可交易 symbol 汇总。"},
        "window_reference": {"daily_requested": ["2023-01", "2026-11"],
                             "last_complete_month_metadata": universe.get("last_complete_month"),
                             "alive_cutoff_metadata": universe.get("alive_cutoff")},
        "summary": summary,
        "sources": sources,
        "symbols": records,
        "pit_monthly": {"summary": {"symbols": len(pit), "empty": sum(v["empty"] for v in pit.values()),
                                    "parse_errors": len(pit_errors)},
                        "records": pit, "errors": pit_errors},
        "unverified": ["PIT 汇总 JSON 与原始 ZIP 的逐行一致性未做独立重算。",
                       "退市标签复用 universe.json 的月份规则，不代表交易所官方状态。",
                       "日线原始数据未与交易所 API 对账；缓存完整性仅限本地实测。"],
    }


def scan_minute() -> dict:
    records = []
    sources = {}
    for dirname in ("minute", "spot_minute"):
        base = CACHE / dirname
        paths = sorted([p for p in base.rglob("*") if p.is_file() and p.suffix.lower() in (".zip", ".csv")]) if base.is_dir() else []
        with ThreadPoolExecutor(max_workers=8) as ex:
            scans = list(ex.map(scan_one, paths))
        sources[dirname] = {"directory": base.relative_to(HERE).as_posix(), "files": len(scans),
                            "bytes": sum(s["path"].stat().st_size for s in scans),
                            "files_with_errors": sum(bool(s["errors"]) for s in scans)}
        for s in scans:
            rel = s["path"].relative_to(base)
            symbol = rel.parts[0] if len(rel.parts) > 1 else s["path"].stem
            m = re.search(r"-1m-(\d{4}-\d{2}-\d{2})", s["path"].name)
            file_date = m.group(1) if m else None
            rows = sorted(s["rows"], key=lambda r: r["ts"])
            ts = [r["ts"] for r in rows]
            issues = price_issues(rows)
            dup = len(ts) - len(set(ts))
            ooo = sum(1 for a, b in zip(ts, ts[1:]) if b <= a)
            observed_dates = sorted({date_from_ms(t) for t in ts})
            unique_ts = set(ts)
            start_ms = int(dt.datetime.combine(dt.date.fromisoformat(file_date), dt.time(), UTC).timestamp() * 1000) if file_date else (min(ts) if ts else 0)
            expected_ts = [start_ms + i * 60_000 for i in range(1440)] if file_date else []
            missing = sum(t not in unique_ts for t in expected_ts) if expected_ts else None
            off_grid = sum((t - start_ms) % 60_000 != 0 for t in ts) if file_date else 0
            date_mismatch = bool(file_date and any(d != file_date for d in observed_dates))
            error = bool(s["errors"])
            rec = {
                "market": dirname, "symbol": symbol, "date": file_date,
                "source_file": s["path"].relative_to(HERE).as_posix(),
                "rows": len(rows), "unique_rows": len(unique_ts),
                "is_1440_rows": len(rows) == 1440,
                "missing_minutes_vs_utc_day": missing,
                "off_grid_minutes": off_grid,
                "duplicate_timestamps": dup,
                "out_of_order_adjacent": ooo,
                "timestamp_date_mismatch": date_mismatch,
                "observed_dates": observed_dates,
                "first_ms": ts[0] if ts else None, "last_ms": ts[-1] if ts else None,
                "file_error": error,
                **issues,
            }
            rec["anomaly_count"] = (len(s["errors"]) + dup + ooo + off_grid + int(date_mismatch) +
                                    int(missing not in (0, None)) + sum(issues.values()))
            records.append(rec)
    records.sort(key=lambda r: (r["market"], r["symbol"], r["date"] or ""))
    summaries = {}
    for market in ("minute", "spot_minute"):
        for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
            rs = [r for r in records if r["market"] == market and r["symbol"] == symbol]
            ok = [r for r in rs if r["rows"] > 0]
            dates = sorted(r["date"] for r in ok if r["date"])
            summaries[f"{market}/{symbol}"] = {
                "days_with_files": len(rs), "days_with_rows": len(ok),
                "first_day": dates[0] if dates else None, "last_day": dates[-1] if dates else None,
                "days_1440_rows": sum(r["is_1440_rows"] for r in ok),
                "short_or_long_days": [{"date": r["date"], "rows": r["rows"]} for r in ok if not r["is_1440_rows"]],
                "total_rows": sum(r["rows"] for r in ok),
                "missing_minutes_total": sum(r["missing_minutes_vs_utc_day"] or 0 for r in ok),
                "duplicate_timestamps_total": sum(r["duplicate_timestamps"] for r in ok),
                "out_of_order_total": sum(r["out_of_order_adjacent"] for r in ok),
                "timestamp_date_mismatch_days": sum(r["timestamp_date_mismatch"] for r in ok),
                "file_error_days": sum(r["file_error"] for r in rs),
                **{f"{k}_total": sum(r[k] for r in ok) for k in
                   ("price_nonpositive", "high_lt_low", "high_lt_open_close", "low_gt_open_close",
                    "volume_negative", "taker_negative", "taker_gt_volume", "off_grid_minutes")},
            }
    all_ok = [r for r in records if r["rows"] > 0]
    return {
        "generated_at": dt.datetime.now(UTC).isoformat(),
        "generated_by": "agents/a01_quality_scan.py",
        "method": {"network_used": False, "interpolation_used": False,
                   "timezone": "UTC", "expected_rows_per_day": 1440,
                   "gap_definition": "仅对存在缓存的日期比较 UTC 00:00–23:59；缺失日期只列缺失，不推断无成交或网络原因。",
                   "taker_tolerance": "taker_buy_volume > volume*(1+1e-9)+1e-12"},
        "sources": sources,
        "summary": {"files": len(records), "days_with_rows": len(all_ok),
                    "days_exactly_1440_rows": sum(r["is_1440_rows"] for r in all_ok),
                    "days_not_1440_rows": sum(not r["is_1440_rows"] for r in all_ok),
                    "anomaly_count": sum(r["anomaly_count"] for r in records),
                    "days_with_anomalies": sum(r["anomaly_count"] > 0 for r in records)},
        "symbols": summaries,
        "per_day": records,
        "unverified": ["未缓存日期是否在交易所存在成交：UNVERIFIED；未联网重试。",
                       "SOL 现货分钟缓存不存在，不能据此判定无成交。",
                       "未做买卖价差、盘口深度或成交级数据校验。"],
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    daily = scan_daily()
    (OUT / "coverage_daily.json").write_text(json.dumps(daily, ensure_ascii=False, indent=1), encoding="utf-8")
    minute = scan_minute()
    (OUT / "coverage_minute.json").write_text(json.dumps(minute, ensure_ascii=False, indent=1), encoding="utf-8")
    print("DAILY", json.dumps(daily["summary"], ensure_ascii=False), flush=True)
    print("MINUTE", json.dumps(minute["summary"], ensure_ascii=False), flush=True)
    for k, v in minute["symbols"].items():
        print(k, json.dumps(v, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
