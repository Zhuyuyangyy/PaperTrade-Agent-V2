"""A11 跨交易所公开行情小样本探针；只访问无需鉴权的公共市场接口。"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "_out" / "A11_cross_exchange_probe.json"
UA = {"User-Agent": "Mozilla/5.0 research-public-data-probe"}
_PROBE_RAW: dict[tuple[str, str, str], list] = {}


def get_json(url: str) -> tuple[object, dict]:
    req = urllib.request.Request(url, headers=UA)
    started = time.perf_counter()
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read()
                status = response.status
            return json.loads(raw), {
                "url": url,
                "http_status": status,
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
                "attempts": attempt + 1,
            }
        except Exception as exc:
            last_error = exc
            time.sleep(0.5 * (2 ** attempt))
    raise last_error if last_error else RuntimeError("request failed")


def ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def binance_funding(symbol: str, start: int, end: int) -> tuple[object, dict]:
    query = urllib.parse.urlencode({"symbol": symbol, "startTime": start, "endTime": end, "limit": 1000})
    return get_json(f"https://fapi.binance.com/fapi/v1/fundingRate?{query}")


def okx_funding(inst_id: str, start: int, end: int) -> tuple[object, dict]:
    query = urllib.parse.urlencode({"instId": inst_id, "after": str(end + 1), "before": str(start + 1), "limit": 100})
    data, meta = get_json(f"https://www.okx.com/api/v5/public/funding-rate-history?{query}")
    if isinstance(data, dict) and data.get("code") == "0":
        data = data.get("data", [])
    return data, meta


def binance_klines(symbol: str, start: int, end: int) -> tuple[object, dict]:
    query = urllib.parse.urlencode({"symbol": symbol, "interval": "1m", "startTime": start, "endTime": end, "limit": 1000})
    return get_json(f"https://fapi.binance.com/fapi/v1/klines?{query}")


def binance_cached_klines(start: int, end: int) -> tuple[object, dict]:
    import sys
    sys.path.insert(0, str(HERE.parent))
    import data
    path = data.CACHE / "minute" / "BTCUSDT" / "BTCUSDT-1m-2026-11-29.zip"
    raw = path.read_bytes()
    rows = [row for row in data.minute_day("BTCUSDT", "2026-11-29") if start <= row[0] <= end]
    return rows, {
        "probe": "binance_klines_BTC",
        "source": "existing_binance_vision_cache",
        "path": str(path),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "rows_returned": len(rows),
        "note": "复用已有官方归档缓存，不重新下载；REST BTC K线探针连续HTTP 418",
    }


def okx_klines(inst_id: str, start: int, end: int) -> tuple[object, dict]:
    query = urllib.parse.urlencode({"instId": inst_id, "bar": "1m", "after": str(end + 1), "before": str(start + 1), "limit": 300})
    data, meta = get_json(f"https://www.okx.com/api/v5/market/history-candles?{query}")
    if isinstance(data, dict) and data.get("code") == "0":
        data = data.get("data", [])
    return data, meta


def summarize_funding(rows: list) -> dict:
    if not rows:
        return {"rows": 0}
    rates = [float(row.get("realizedRate", row.get("fundingRate", 0))) for row in rows]
    stamps = [int(row.get("fundingTime", 0)) for row in rows]
    normalized = [round(stamp / 1000) * 1000 for stamp in stamps]
    deltas = sorted({b - a for a, b in zip(normalized, normalized[1:]) if b > a})
    return {
        "rows": len(rows),
        "first_funding_time": datetime.fromtimestamp(min(stamps) / 1000, timezone.utc).isoformat(),
        "last_funding_time": datetime.fromtimestamp(max(stamps) / 1000, timezone.utc).isoformat(),
        "raw_unique_intervals_ms": sorted({b - a for a, b in zip(stamps, stamps[1:]) if b > a}),
        "unique_intervals_ms": deltas,
        "min_rate": min(rates),
        "max_rate": max(rates),
        "mean_rate": sum(rates) / len(rates),
        "positive_share": sum(rate > 0 for rate in rates) / len(rates),
        "negative_share": sum(rate < 0 for rate in rates) / len(rates),
        "first_row": rows[0],
        "last_row": rows[-1],
    }


def summarize_klines(rows: list, okx: bool = False) -> dict:
    if not rows:
        return {"rows": 0}
    rows = sorted(rows, key=lambda row: int(row[0]))
    stamps = [int(row[0]) for row in rows]
    close_index = 4
    gaps = [b - a for a, b in zip(stamps, stamps[1:]) if b > a]
    return {
        "rows": len(rows),
        "first_open_utc": datetime.fromtimestamp(min(stamps) / 1000, timezone.utc).isoformat(),
        "last_open_utc": datetime.fromtimestamp(max(stamps) / 1000, timezone.utc).isoformat(),
        "unique_step_ms": sorted(set(gaps)),
        "missing_1m_steps": sum(gap > 60_000 for gap in gaps),
        "first_row": rows[0],
        "last_row": rows[-1],
        "close_field_index": close_index,
    }


def main() -> None:
    start, end = ms("2026-11-01"), ms("2026-11-30")
    k_start, k_end = ms("2026-11-29T19:01"), ms("2026-11-29T23:59:59.999")
    result = {
        "scope": "公开、免鉴权市场接口；无账户、下单、提现或私有钱包接口",
        "windows_utc": {
            "funding": ["2026-11-01T00:00:00+00:00", "2026-11-30T23:59:59.999+00:00"],
            "klines": ["2026-11-29T19:01:00+00:00", "2026-11-29T23:59:59.999+00:00"],
        },
        "requests": [],
        "symbols": {},
    }

    calls = [
        ("binance_funding_BTC", lambda: binance_funding("BTCUSDT", start, end)),
        ("okx_funding_BTC", lambda: okx_funding("BTC-USDT-SWAP", start, end)),
        ("binance_funding_ETH", lambda: binance_funding("ETHUSDT", start, end)),
        ("okx_funding_ETH", lambda: okx_funding("ETH-USDT-SWAP", start, end)),
        ("binance_klines_BTC", lambda: binance_cached_klines(k_start, k_end)),
        ("okx_klines_BTC", lambda: okx_klines("BTC-USDT-SWAP", k_start, k_end)),
        ("binance_klines_ETH", lambda: binance_klines("ETHUSDT", k_start, k_end)),
        ("okx_klines_ETH", lambda: okx_klines("ETH-USDT-SWAP", k_start, k_end)),
    ]
    for name, call in calls:
        try:
            data, meta = call()
            meta["probe"] = name
            meta["ok"] = True
            if name.endswith("BTC") or name.endswith("ETH"):
                symbol = name.rsplit("_", 1)[-1]
                kind = name.split("_")[1]
                venue = name.split("_")[0]
                entry = result["symbols"].setdefault(symbol, {})
                venue_entry = entry.setdefault(venue, {})
                if kind == "funding":
                    rows = sorted(data, key=lambda row: int(row.get("fundingTime", 0)))
                    _PROBE_RAW[(symbol, venue, kind)] = rows
                    venue_entry["funding"] = summarize_funding(rows)
                else:
                    rows = sorted(data, key=lambda row: int(row[0]))
                    _PROBE_RAW[(symbol, venue, kind)] = rows
                    venue_entry["klines"] = summarize_klines(rows, okx=name.startswith("okx"))
        except Exception as exc:  # 网络/接口失败必须记录，不能当成空数据
            meta = {"probe": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        result["requests"].append(meta)

    # 只在两所实际返回的共同结算时刻上比较，不插值、不把预测费率当已实现。
    for symbol, venues in result["symbols"].items():
        b_fund = venues.get("binance", {}).get("funding", {})
        o_fund = venues.get("okx", {}).get("funding", {})
        if b_fund.get("rows") and o_fund.get("rows"):
            b_rows = sorted(_PROBE_RAW[(symbol, "binance", "funding")], key=lambda row: int(row["fundingTime"]))
            o_rows = sorted(_PROBE_RAW[(symbol, "okx", "funding")], key=lambda row: int(row["fundingTime"]))
            b_map = {round(int(row["fundingTime"]) / 1000) * 1000: float(row["fundingRate"]) for row in b_rows if row.get("rateType", "Regular") == "Regular"}
            o_map = {round(int(row["fundingTime"]) / 1000) * 1000: float(row["realizedRate"]) for row in o_rows}
            common = sorted(set(b_map) & set(o_map))
            diffs = [o_map[t] - b_map[t] for t in common]
            venues["funding_alignment"] = {
                "common_settlements": len(common),
                "first_common_utc": datetime.fromtimestamp(common[0] / 1000, timezone.utc).isoformat() if common else None,
                "last_common_utc": datetime.fromtimestamp(common[-1] / 1000, timezone.utc).isoformat() if common else None,
                "mean_okx_minus_binance_bps_per_settlement": sum(diffs) / len(diffs) * 10000 if diffs else None,
                "sum_absolute_difference_bps_per_unit_notional": sum(abs(diff) for diff in diffs) * 10000,
                "share_binance_rate_higher": sum(diff < 0 for diff in diffs) / len(diffs) if diffs else None,
                "interpretation": "正差值=做多Binance/做空OKX每单位名义本金的毛资金费现金流；未扣成本，不代表可执行利润",
            }
        b_k = venues.get("binance", {}).get("klines", {})
        o_k = venues.get("okx", {}).get("klines", {})
        if b_k.get("rows") and o_k.get("rows"):
            b_map = {int(row[0]): float(row[4]) for row in _PROBE_RAW[(symbol, "binance", "klines")]}
            o_map = {int(row[0]): float(row[4]) for row in _PROBE_RAW[(symbol, "okx", "klines")]}
            common = sorted(set(b_map) & set(o_map))
            spreads = [(o_map[t] / b_map[t] - 1) * 10000 for t in common]
            venues["kline_alignment"] = {
                "common_minutes": len(common),
                "mean_okx_minus_binance_bps": sum(spreads) / len(spreads) if spreads else None,
                "mean_absolute_close_gap_bps": sum(abs(spread) for spread in spreads) / len(spreads) if spreads else None,
                "max_absolute_close_gap_bps": max(map(abs, spreads)) if spreads else None,
                "note": "两所最新价K线不是同一订单簿的可成交报价；该价差不能直接当作套利利润",
            }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
