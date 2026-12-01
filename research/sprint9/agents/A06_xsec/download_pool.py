"""下载资产池的日线（月包 + 末月日包），存 `_cache/xsec_daily/{sym}/`。

## 设计要点

1. **只下 _month_index 里真实存在的月**，不做逐日降级。退市币的缺失月是
   真实信息（合约已下架），不是下载失败。
2. **含 2026-11 的日包**：S3 的月度包滞后到次月中旬，2026-11 只有逐日文件
   （实测到 2026-11-29，11-30 尚未发布）。
3. 热身期从 2022-08 起：月度调仓在月初取 60 日动量，需要前推到 2022-06。
4. 失败标 BLOCKED，不插值、不用邻近月填补。

输出：`_cache/xsec_daily/{sym}.csv`（t,o,h,l,c,v,qv,ntrades,takerbuy）
"""

from __future__ import annotations

import json
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
import data as D                                     # noqa: E402

WARM_START = "2022-08"      # 热身期起点
LAST_MONTH = "2026-10"      # 月度包最后一期
TAIL_DAILY = ("2026-11-01", "2026-11-29")   # 末月逐日补齐

ROOT = D.CACHE / "xsec_daily"


def _raw_rows(sym: str, ym: str) -> list[list[float]] | None:
    """完整字段的月包（含 quote_volume / count / taker_buy），None=缺失。"""
    name = f"{sym}-1d-{ym}"
    dest = ROOT / "raw" / sym / f"{name}.zip"
    url = f"{D.S3}/data/futures/um/monthly/klines/{sym}/1d/{name}.zip"
    try:
        D._fetch_zip(url, dest, retries=3)
    except Exception:                                # noqa: BLE001
        return None
    return _parse(dest)


def _parse(dest: Path) -> list[list[float]]:
    """保留全部需要的列：[t,o,h,l,c,v,qv,count,taker_buy_quote]。"""
    out = []
    with zipfile.ZipFile(dest) as z:
        for n in z.namelist():
            if not n.endswith(".csv"):
                continue
            for line in z.read(n).decode("utf-8", "replace").splitlines():
                p = line.split(",")
                if len(p) < 11 or p[0][:1].isalpha():
                    continue
                try:
                    t = int(p[0])
                    if t > D.MICROSECOND_THRESHOLD:
                        t //= 1000
                    out.append([t, float(p[1]), float(p[2]), float(p[3]),
                                float(p[4]), float(p[5]), float(p[7]),
                                float(p[8]), float(p[10])])
                except (ValueError, IndexError):
                    continue
    return out


def _daily(sym: str, date: str) -> list[list[float]] | None:
    name = f"{sym}-1d-{date}"
    dest = ROOT / "raw" / sym / f"{name}.zip"
    url = f"{D.S3}/data/futures/um/daily/klines/{sym}/1d/{name}.zip"
    try:
        D._fetch_zip(url, dest, retries=2)
    except Exception:                                # noqa: BLE001
        return None
    return _parse(dest)


def build(sym: str, months: list[str]) -> dict:
    rows: list[list[float]] = []
    missing: list[str] = []
    for ym in months:
        r = _raw_rows(sym, ym)
        if r is None:
            missing.append(ym)
        else:
            rows += r
    tail = []
    # **只在 2026-10 有数据时**才去补 2026-11 的逐日包。
    # 退市标的不可能末月还有数据，若照补会每个 symbol 白打 29 次 404，
    # 每次都带 0.6/1.2s 退避 —— 190 个 symbol 会被这一处能耗掉半小时。
    if months and months[-1] == LAST_MONTH:
        import datetime as dt
        d0 = dt.date.fromisoformat(TAIL_DAILY[0])
        d1 = dt.date.fromisoformat(TAIL_DAILY[1])
        d = d0
        while d <= d1:
            r = _daily(sym, d.isoformat())
            if r is None:
                missing.append(d.isoformat())
            else:
                tail += r
            d += dt.timedelta(days=1)
    rows += tail
    rows.sort(key=lambda x: x[0])
    seen, uniq = set(), []
    for r in rows:
        if r[0] in seen:
            continue
        seen.add(r[0])
        uniq.append(r)
    if not uniq:
        return {"symbol": sym, "status": "BLOCKED", "rows": 0}
    dest = ROOT / f"{sym}.csv"
    lines = ["t,o,h,l,c,v,qv,ntrades,takerbuy_qv"]
    for r in uniq:
        lines.append(",".join([str(r[0])] + [f"{x:.10g}" for x in r[1:]]))
    D._atomic_write(dest, ("\n".join(lines) + "\n").encode())
    import datetime as dt
    f = dt.datetime.utcfromtimestamp(uniq[0][0] / 1000).date().isoformat()
    l = dt.datetime.utcfromtimestamp(uniq[-1][0] / 1000).date().isoformat()
    return {"symbol": sym, "status": "OK", "rows": len(uniq),
            "first": f, "last": l,
            "tail_days": len({r[0] for r in tail}),
            "missing_months": [m for m in missing if len(m) == 7],
            "missing_tail": [m for m in missing if len(m) == 10]}


def main() -> None:
    idx = json.loads((ROOT / "_month_index.json").read_text(encoding="utf-8"))
    pool = [l.strip() for l in (ROOT / "_pool.txt").read_text().splitlines()
            if l.strip()]
    print(f"池子 {len(pool)} 个 symbol")
    def job(sym: str) -> dict:
        months = [m for m in idx.get(sym, [])
                  if WARM_START <= m <= LAST_MONTH]
        return build(sym, months)
    res = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for i, r in enumerate(ex.map(job, pool), 1):
            res.append(r)
            if i % 20 == 0:
                print(f"  {i}/{len(pool)}")
    D._atomic_write(ROOT / "_dl_report.json",
                    json.dumps(res, ensure_ascii=False, indent=0).encode())
    ok = [r for r in res if r["status"] == "OK"]
    print(f"完成 OK {len(ok)} / BLOCKED {len(res)-len(ok)}")
    for r in res:
        if r["status"] != "OK":
            print("  BLOCKED", r["symbol"])


if __name__ == "__main__":
    main()
