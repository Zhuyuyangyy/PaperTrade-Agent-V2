"""Sprint 9 A10: public-archive feasibility pilot; no exchange trading API."""
from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / "research/sprint9/agents/A10_term_basis_data"
OUT = ROOT / "research/sprint9/_out/term_basis_manifest.json"
BASE = "https://data.binance.vision/data/futures/um/"
SYMBOL = "BTCUSDT_250926"
MONTH = "2025-09"
DAYS = calendar.monthrange(2025, 9)[1]


def fetch(rel: str) -> tuple[bytes, bytes, str]:
    path = CACHE / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with urllib.request.urlopen(BASE + rel, timeout=60) as response:
            path.write_bytes(response.read())
    with urllib.request.urlopen(BASE + rel + ".CHECKSUM", timeout=30) as response:
        checksum = response.read()
    data = path.read_bytes()
    expected = checksum.decode().split()[0]
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise RuntimeError(f"checksum mismatch: {rel}")
    return data, checksum, actual


def rows(rel: str) -> tuple[list[list[str]], list[str]]:
    data, checksum, sha = fetch(rel)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = [name for name in archive.namelist() if name.endswith(".csv")]
        if len(names) != 1:
            raise RuntimeError(f"expected one CSV: {rel}, got {names}")
        text = archive.read(names[0]).decode()
    lines = list(csv.reader(io.StringIO(text)))
    has_header = not lines[0][0].isdigit()
    return (lines[1:], lines[0]) if has_header else (lines, [])


def norm_ts(value: str) -> int:
    number = int(value)
    return number // 1000 if abs(number) > 10**14 else number


def kline_summary(rel: str) -> dict:
    data, header = rows(rel)
    times = [norm_ts(row[0]) for row in data]
    prices = [float(row[4]) for row in data]
    return {
        "path": rel,
        "rows": len(data),
        "header": header,
        "first_open_utc": datetime.fromtimestamp(min(times) / 1000, timezone.utc).isoformat(),
        "last_open_utc": datetime.fromtimestamp(max(times) / 1000, timezone.utc).isoformat(),
        "first_close": prices[0],
        "last_close": prices[-1],
        "strictly_increasing_timestamps": all(a < b for a, b in zip(times, times[1:])),
        "nonpositive_price_rows": sum(price <= 0 for price in prices),
        "close_time_minus_open_time_ms": [int(row[6]) - int(row[0]) for row in data[:1]],
        "sha256": hashlib.sha256(CACHE.joinpath(rel).read_bytes()).hexdigest(),
        "checksum_verified": True,
    }


def main() -> None:
    monthly = {
        "delivery_klines": f"monthly/klines/{SYMBOL}/1m/{SYMBOL}-1m-{MONTH}.zip",
        "spot_klines": f"monthly/klines/BTCUSDT/1m/BTCUSDT-1m-{MONTH}.zip",
        "perp_klines": f"monthly/klines/BTCUSDT/1m/BTCUSDT-1m-{MONTH}.zip",
        "perp_funding": f"monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{MONTH}.zip",
    }
    result = {"generated_at_utc": datetime.now(timezone.utc).isoformat(), "pilot": {"symbol": SYMBOL, "month": MONTH}, "files": {}}
    for name, rel in monthly.items():
        try:
            if name == "perp_funding":
                data, header = rows(rel)
                rates = [float(row[2]) for row in data]
                times = [int(row[0]) for row in data]
                result["files"][name] = {
                    "path": rel, "rows": len(data), "header": header,
                    "first_calc_time": datetime.fromtimestamp(min(times) / 1000, timezone.utc).isoformat(),
                    "last_calc_time": datetime.fromtimestamp(max(times) / 1000, timezone.utc).isoformat(),
                    "rate_sum": sum(rates), "rate_min": min(rates), "rate_max": max(rates),
                    "strictly_increasing_timestamps": all(a < b for a, b in zip(times, times[1:])),
                    "sha256": hashlib.sha256(CACHE.joinpath(rel).read_bytes()).hexdigest(),
                    "checksum_verified": True,
                }
            else:
                result["files"][name] = kline_summary(rel)
        except Exception as exc:
            result["files"][name] = {"path": rel, "error": repr(exc)}
    spot_rel = "monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-09.zip"
    # USD-M klines and spot klines are distinct collections; spot comes from data/spot.
    spot_url = "https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-09.zip"
    spot_path = CACHE / "spot/BTCUSDT-1m-2025-09.zip"
    spot_path.parent.mkdir(parents=True, exist_ok=True)
    if not spot_path.exists():
        with urllib.request.urlopen(spot_url, timeout=60) as response:
            spot_path.write_bytes(response.read())
    with urllib.request.urlopen(spot_url + ".CHECKSUM", timeout=30) as response:
        spot_checksum = response.read()
    assert hashlib.sha256(spot_path.read_bytes()).hexdigest() == spot_checksum.decode().split()[0]
    with zipfile.ZipFile(spot_path) as archive:
        text = archive.read(archive.namelist()[0]).decode()
    spot_rows = list(csv.reader(io.StringIO(text)))
    result["files"]["spot_klines"] = {
        "path": "data/spot/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-09.zip",
        "rows": len(spot_rows), "first_close": float(spot_rows[0][4]), "last_close": float(spot_rows[-1][4]),
        "sha256": hashlib.sha256(spot_path.read_bytes()).hexdigest(), "checksum_verified": True,
    }
    metrics = []
    for day in range(1, DAYS + 1):
        rel = f"daily/metrics/{SYMBOL}/{SYMBOL}-metrics-{MONTH}-{day:02d}.zip"
        try:
            data, header = rows(rel)
            metrics.append({"day": day, "rows": len(data), "header": header})
        except Exception as exc:
            metrics.append({"day": day, "error": repr(exc)})
    result["delivery_metrics_daily"] = metrics
    result["delivery_metrics_total_rows"] = sum(item.get("rows", 0) for item in metrics)
    mark_rel = f"daily/markPriceKlines/{SYMBOL}/1m/{SYMBOL}-1m-{MONTH}-26.zip"
    try:
        result["delivery_mark_price_last_day"] = kline_summary(mark_rel)
    except Exception as exc:
        result["delivery_mark_price_last_day"] = {"path": mark_rel, "error": repr(exc)}
    delivery_rows, _ = rows(monthly["delivery_klines"])
    perp_rows, _ = rows(monthly["perp_klines"])
    delivery = {norm_ts(row[0]): float(row[4]) for row in delivery_rows}
    perp = {norm_ts(row[0]): float(row[4]) for row in perp_rows}
    spot = {norm_ts(row[0]): float(row[4]) for row in spot_rows}
    aligned = sorted(set(delivery) & set(perp) & set(spot))
    basis = {timestamp: (delivery[timestamp] / spot[timestamp] - 1.0) for timestamp in aligned}
    # Descriptive basis only; these are not strategy returns.
    expiry = datetime(2025, 9, 26, 8, 0, tzinfo=timezone.utc)
    expiry_ms = int(expiry.timestamp() * 1000)
    snapshots = {}
    positive = [row for row in delivery_rows if float(row[5]) > 0]
    last_positive = norm_ts(positive[-1][0])
    pre_expiry = [timestamp for timestamp in aligned if expiry_ms - 30 * 60000 <= timestamp < expiry_ms]
    for label, timestamp in [("month_start", aligned[0]), ("last_positive_volume_bar", last_positive), ("last_common_bar", aligned[-1])]:
        snapshots[label] = {
            "open_time_utc": datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat(),
            "delivery_close": delivery[timestamp], "perp_close": perp[timestamp], "spot_close": spot[timestamp],
            "delivery_minus_spot_bps": (delivery[timestamp] - spot[timestamp]) / spot[timestamp] * 10000,
            "delivery_minus_perp_bps": (delivery[timestamp] - perp[timestamp]) / perp[timestamp] * 10000,
        }
    snapshots["last_common_bar"]["minutes_before_nominal_expiry"] = (expiry_ms - aligned[-1]) / 60000
    result["delivery_tail_diagnostic"] = {
        "positive_volume_rows": len(positive), "zero_volume_rows": len(delivery_rows) - len(positive),
        "last_positive_volume_open_utc": snapshots["last_positive_volume_bar"]["open_time_utc"],
        "last_positive_volume_base": float(positive[-1][5]),
        "zero_volume_rows_after_nominal_expiry": sum(norm_ts(row[0]) >= expiry_ms and float(row[5]) == 0 for row in delivery_rows),
        "pre_expiry_30m_basis_bps_min": min((delivery[t] / spot[t] - 1) * 10000 for t in pre_expiry),
        "pre_expiry_30m_basis_bps_max": max((delivery[t] / spot[t] - 1) * 10000 for t in pre_expiry),
        "pre_expiry_30m_last_basis_bps": (delivery[pre_expiry[-1]] / spot[pre_expiry[-1]] - 1) * 10000,
        "warning": "到期后零成交填充行不是可交易行情；最后收盘价不等于官方30分钟指数平均结算价。",
    }
    result["basis_descriptive"] = {
        "aligned_minutes": len(aligned), "delivery_only_minutes": len(set(delivery) - set(spot)),
        "spot_minutes_after_delivery_end": len(set(spot) - set(delivery)),
        "delivery_spot_basis_bps_min": min(basis.values()) * 10000,
        "delivery_spot_basis_bps_max": max(basis.values()) * 10000,
        "snapshots": snapshots,
        "warning": "仅价格基差描述，不是 cash-and-carry 已实现收益；未计费用、资金成本、保证金、滑点、展期。",
    }
    funding_rows, funding_header = rows(monthly["perp_funding"])
    result["perp_funding_descriptive"] = {
        "header": funding_header, "rows": funding_rows,
        "warning": "资金费为永续市场同期现金流，不等于期限基差策略收益。",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
