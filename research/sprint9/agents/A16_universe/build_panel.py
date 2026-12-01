"""从 _cache/daily 的全部月包离线重建 1000 标的日线面板。

不下载任何东西。Sprint 9 的 A06 只用了 35 个 symbol，原因是
`_cache/xsec_daily` 只有 43 个 raw 目录，而不是数据不存在——
`_cache/daily` 里 1080 个 symbol、25,385 个月包全在。

产出 `_tmp/panel.npz`：dates(str), symbols(str), close/f(float32), qv/f。
用于回答「927 标的全宇宙横截面到底有没有可交易的东西」。
"""
from __future__ import annotations

import os
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
# HERE = research/sprint9/agents/A16_universe
#   parents[0] = agents, parents[1] = sprint9   ← 目录层级要退两层，不是一层
SPRINT = HERE.parents[1]
CACHE = SPRINT / "_cache" / "daily"
TMP = SPRINT / "_tmp"
TMP.mkdir(exist_ok=True)

MONTH_RE = re.compile(r"-1d-(\d{4}-\d{2})\.zip$")
MICRO = 10 ** 14


def parse_zip(path: Path) -> list[tuple[int, float, float, float]]:
    """返回 [(ms, close, quote_volume, high_low_range_pct)]。"""
    out = []
    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if not n.endswith(".csv"):
                    continue
                for line in z.read(n).decode("utf-8", "replace").splitlines():
                    p = line.split(",")
                    if len(p) < 8 or p[0][:1].isalpha():
                        continue
                    try:
                        t = int(p[0])
                        if t > MICRO:
                            t //= 1000
                        h, l, c = float(p[2]), float(p[3]), float(p[4])
                        qv = float(p[7])
                        if c <= 0:
                            continue
                        rng = (h - l) / c
                        out.append((t, c, qv, rng))
                    except (ValueError, IndexError):
                        continue
    except Exception:
        return []
    return out


def load_symbol(sym: str) -> tuple[str, dict[int, tuple[float, float, float]]]:
    d = CACHE / sym
    rows: dict[int, tuple[float, float, float]] = {}
    if not d.is_dir():
        return sym, rows
    for f in sorted(os.listdir(d)):
        if not MONTH_RE.search(f):
            continue
        for t, c, qv, rng in parse_zip(d / f):
            rows[t] = (c, qv, rng)   # 月包边界重叠时后者覆盖，值相同
    return sym, rows


def main() -> None:
    syms = sorted(s for s in os.listdir(CACHE) if (CACHE / s).is_dir())
    print(f"symbols on disk: {len(syms)}", flush=True)

    data: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for i, (sym, rows) in enumerate(ex.map(load_symbol, syms), 1):
            if rows:
                data[sym] = rows
            if i % 100 == 0:
                print(f"  {i}/{len(syms)} kept={len(data)}", flush=True)

    all_days = sorted({t for rows in data.values() for t in rows})
    day_ix = {t: i for i, t in enumerate(all_days)}
    syms_ok = [s for s in syms if s in data]
    n_d, n_s = len(all_days), len(syms_ok)
    print(f"panel: {n_d} days x {n_s} symbols", flush=True)

    close = np.full((n_d, n_s), np.nan, dtype=np.float32)
    qv = np.full((n_d, n_s), np.nan, dtype=np.float32)
    rng = np.full((n_d, n_s), np.nan, dtype=np.float32)
    for j, s in enumerate(syms_ok):
        rows = data[s]
        idx = np.fromiter((day_ix[t] for t in rows), dtype=np.int32, count=len(rows))
        vals = list(rows.values())
        close[idx, j] = [v[0] for v in vals]
        qv[idx, j] = [v[1] for v in vals]
        rng[idx, j] = [v[2] for v in vals]

    import datetime as dt
    dates = np.array([dt.datetime.utcfromtimestamp(t / 1000).date().isoformat()
                      for t in all_days])
    np.savez_compressed(TMP / "panel.npz", dates=dates,
                        symbols=np.array(syms_ok), close=close, qv=qv, rng=rng)
    print(f"saved {TMP / 'panel.npz'} "
          f"{(TMP / 'panel.npz').stat().st_size / 1e6:.1f}MB", flush=True)


if __name__ == "__main__":
    main()