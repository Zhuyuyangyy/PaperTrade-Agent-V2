"""A03：下载 BTC/ETH/SOL 最近 60 天的 1m K 线。

全部走 data.minute_day()，命中缓存直接返回，缺失才下。
并发下载会由 data.py 的文件级缓存 + 原子写保证安全；但为了不对
A01/A02 的同时下载造成 S3 压测，这里用少量线程（4）即可。
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data import minute_day  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
START = date(2026, 9, 25)
END = date(2026, 11, 29)


def daterange(a: date, b: date):
    d = a
    while d <= b:
        yield d.isoformat()
        d += timedelta(days=1)


def one(sym: str, day: str) -> tuple[str, str, int, str]:
    try:
        rows = minute_day(sym, day)
        return sym, day, len(rows), ""
    except Exception as exc:                       # noqa: BLE001
        return sym, day, 0, repr(exc)[:120]


def main() -> None:
    jobs = [(s, d) for s in SYMBOLS for d in daterange(START, END)]
    ok = miss = 0
    bad = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for sym, day, n, err in ex.map(lambda j: one(*j), jobs):
            if n >= 1000:
                ok += 1
            else:
                miss += 1
                bad.append((sym, day, n, err))
    print(f"OK(>=1000根)={ok}  缺失/异常={miss}  总任务={len(jobs)}")
    for b in bad[:40]:
        print("  MISS", b)


if __name__ == "__main__":
    main()
