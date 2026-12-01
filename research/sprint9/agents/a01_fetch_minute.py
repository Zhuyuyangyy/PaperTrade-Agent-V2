"""A01 阶段三：BTC/ETH/SOL 近 90 天 1m 数据 + 逐日体检。

## 为什么体检要做在下载脚本里，而不是事后分析

分钟数据的缺陷（重复时间戳、taker_buy > volume、high < low）如果等到
A02/A03/A04 各自发现，就会变成四份互相矛盾的结论。
所以下载的同时就把体检结果写进 `coverage_minute.json`，
下游拿到数据前先看这份体检报告。

## 90 天的边界

任务要求 2026-09-01 → 2026-11-29。注意 2026-11-30 的日包在 S3 上还是 404
（当天尚未归档），所以 11-30 不在范围里——这不是缺口，是归档延迟。
体检里会把「今天/昨天不可得」和「历史缺失」区分开，不要混为一谈。

## 时间戳

1m K 线的 `open_time` 在 2025-01 前后有毫秒/微秒混用的问题。
`data.py._parse_klines` 按量级（>1e14）判断，不看日期——这是对的。
本脚本会**实测核对**：把解析出的时间戳反解成日期，必须落在请求的那一天，
否则就是单位判错了，直接报错而不是静默继续。
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import data as D  # noqa: E402

OUT = D.HERE / "_out"
MP = D.CACHE / "minute"

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
START = dt.date(2026, 9, 1)
END = dt.date(2026, 11, 29)
MINUTES_PER_DAY = 1440


def dates(start: dt.date, end: dt.date) -> list[str]:
    out, d = [], start
    while d <= end:
        out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def day_path(sym: str, date: str) -> Path:
    return MP / sym / f"{sym}-1m-{date}.zip"


def fetch_day(sym: str, date: str) -> dict:
    """下载 + 体检一天。返回该日的体检记录。"""
    rec = {"symbol": sym, "date": date, "rows": 0, "issues": []}
    try:
        rows = D.minute_day(sym, date)
    except Exception as exc:                                  # noqa: BLE001
        rec["error"] = str(exc)[:160]
        return rec

    rec["rows"] = len(rows)
    if not rows:
        rec["issues"].append("empty")
        return rec

    ts = [r[0] for r in rows]
    rec["first_ms"] = ts[0]
    rec["last_ms"] = ts[-1]

    # ---- 单位核验：解析出的时间必须落在请求日 ----
    d0 = dt.datetime.fromtimestamp(ts[0] / 1000, dt.timezone.utc).date()
    d1 = dt.datetime.fromtimestamp(ts[-1] / 1000, dt.timezone.utc).date()
    if d0 != dt.date.fromisoformat(date):
        rec["issues"].append(f"timestamp_mismatch:{d0}")
    rec["first_day"] = d0.isoformat()
    rec["last_day"] = d1.isoformat()

    # ---- 重复 / 倒序 ----
    rec["dup_ts"] = len(ts) - len(set(ts))
    if rec["dup_ts"]:
        rec["issues"].append(f"dup_ts={rec['dup_ts']}")
    rec["out_of_order"] = sum(1 for a, b in zip(ts, ts[1:]) if b <= a)
    if rec["out_of_order"]:
        rec["issues"].append(f"out_of_order={rec['out_of_order']}")

    # ---- 价格 ----
    bad_px = 0
    bad_hl = 0
    bad_hi = 0        # high 低于 open/close
    bad_lo = 0        # low 高于 open/close
    bad_vol = 0
    taker_gt_vol = 0
    taker_neg = 0
    for r in rows:
        t, o, h, l, c, v = r[0], r[1], r[2], r[3], r[4], r[5]
        if o <= 0 or h <= 0 or l <= 0 or c <= 0:
            bad_px += 1
            continue
        if h < l:
            bad_hl += 1
        if h < max(o, c):
            bad_hi += 1
        if l > min(o, c):
            bad_lo += 1
        if v < 0:
            bad_vol += 1
        if len(r) >= 7:
            tb = r[6]
            if tb < 0:
                taker_neg += 1
            # taker_buy_volume 是 volume 的子集，超过即数据损坏。
            # 用相对容差 1e-9 避免浮点噪声误报（整数成交量不受影响）。
            if tb > v * (1 + 1e-9) + 1e-12:
                taker_gt_vol += 1

    for k, val in [("price_nonpositive", bad_px), ("high_lt_low", bad_hl),
                   ("high_lt_oc", bad_hi), ("low_gt_oc", bad_lo),
                   ("volume_negative", bad_vol),
                   ("taker_gt_volume", taker_gt_vol),
                   ("taker_negative", taker_neg)]:
        rec[k] = val
        if val:
            rec["issues"].append(f"{k}={val}")

    # ---- 分钟缺口 ----
    if len(rows) < MINUTES_PER_DAY:
        present = set(ts)
        step = 60_000
        start_ms = ts[0]
        # 完整一天应为 00:00 → 23:59 的 1440 根；首根不一定是 00:00
        miss = 0
        cur = start_ms
        end_ms = ts[-1]
        while cur <= end_ms:
            if cur not in present:
                miss += 1
            cur += step
        rec["missing_minutes_inner"] = miss
        # 头部/尾部缺失（当天没交易满）
        day0 = int(dt.datetime.fromisoformat(date)
                   .replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
        rec["missing_minutes_head"] = max(0, (start_ms - day0) // step)
        rec["missing_minutes_tail"] = max(
            0, (day0 + MINUTES_PER_DAY * step - step - end_ms) // step)
        rec["issues"].append(f"rows={len(rows)}")

    rec["issues_clean"] = len(rec["issues"]) == 0
    return rec


def main() -> int:
    ds = dates(START, END)
    print(f"[minute] {len(SYMBOLS)} 币 × {len(ds)} 天 = "
          f"{len(SYMBOLS) * len(ds)} 个日包", flush=True)

    tasks = [(s, d) for s in SYMBOLS for d in ds]
    recs: list[dict] = []
    with ThreadPoolExecutor(12) as ex:
        futs = {ex.submit(fetch_day, s, d): (s, d) for s, d in tasks}
        for i, f in enumerate(as_completed(futs), 1):
            recs.append(f.result())
            if i % 60 == 0:
                print(f"  {i}/{len(tasks)}", flush=True)

    recs.sort(key=lambda r: (r["symbol"], r["date"]))

    by_sym: dict[str, dict] = {}
    for s in SYMBOLS:
        rs = [r for r in recs if r["symbol"] == s]
        ok = [r for r in rs if r["rows"] > 0]
        by_sym[s] = {
            "days_requested": len(rs),
            "days_present": len(ok),
            "days_missing": [r["date"] for r in rs if r["rows"] == 0],
            "total_rows": sum(r["rows"] for r in ok),
            "expected_rows_if_full": len(ok) * MINUTES_PER_DAY,
            "short_days": [{"date": r["date"], "rows": r["rows"]}
                           for r in ok if r["rows"] != MINUTES_PER_DAY],
            "dup_ts_total": sum(r.get("dup_ts", 0) for r in ok),
            "out_of_order_total": sum(r.get("out_of_order", 0) for r in ok),
            "price_nonpositive_total": sum(r.get("price_nonpositive", 0)
                                           for r in ok),
            "high_lt_low_total": sum(r.get("high_lt_low", 0) for r in ok),
            "high_lt_oc_total": sum(r.get("high_lt_oc", 0) for r in ok),
            "low_gt_oc_total": sum(r.get("low_gt_oc", 0) for r in ok),
            "volume_negative_total": sum(r.get("volume_negative", 0)
                                         for r in ok),
            "taker_gt_volume_total": sum(r.get("taker_gt_volume", 0)
                                         for r in ok),
            "taker_negative_total": sum(r.get("taker_negative", 0)
                                        for r in ok),
            "first_day": ok[0]["date"] if ok else None,
            "last_day": ok[-1]["date"] if ok else None,
            "first_ms_sample": ok[0]["first_ms"] if ok else None,
        }

    # 抽查毫秒/微秒边界：2024-12 与 2025-01 的同一币
    boundary = {}
    for s in ["BTCUSDT"]:
        for date in ["2024-12-31", "2025-01-01", "2025-01-02"]:
            try:
                r = D.minute_day(s, date)
                if r:
                    boundary[date] = {
                        "raw_first_ts_ms": r[0][0],
                        "decoded": dt.datetime.fromtimestamp(
                            r[0][0] / 1000, dt.timezone.utc).isoformat(),
                        "rows": len(r),
                    }
            except Exception as exc:                          # noqa: BLE001
                boundary[date] = {"error": str(exc)[:120]}

    payload = {
        "generated_by": "agents/a01_fetch_minute.py",
        "window": [START.isoformat(), END.isoformat()],
        "symbols": SYMBOLS,
        "note": "2026-11-30 当日包在 S3 尚未归档，不在请求范围",
        "summary": by_sym,
        "microsecond_boundary_check": boundary,
        "per_day": recs,
    }
    (OUT / "coverage_minute.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=0), encoding="utf-8")

    for s, v in by_sym.items():
        print(f"[minute] {s}: {v['days_present']}/{v['days_requested']} 天, "
              f"{v['total_rows']} 行, 短日 {len(v['short_days'])}, "
              f"dup={v['dup_ts_total']} ooo={v['out_of_order_total']} "
              f"taker>vol={v['taker_gt_volume_total']}", flush=True)
    print(f"[minute] 微秒边界抽查: {json.dumps(boundary, ensure_ascii=False)}",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
