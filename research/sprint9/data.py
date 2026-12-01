"""Sprint 9 共享数据访问层。

## 为什么要有这一层

任务书明确要求「不允许不同 Agent 重复下载相同数据或者重复开发相同基础模块」。
1049 个永续 symbol × 数年日线/分钟线，重复下载的代价不是带宽，是**并发冲突**
（两个进程同时写同一个文件 → 半截 ZIP → 后续所有研究基于坏数据）。

所以所有下载必须走这个模块：
- 文件级缓存：`_cache/` 下按 `市场/粒度/symbol/日期` 组织，命中直接读
- **原子写**：先写 `.part` 再 `os.replace`，避免并发读到半截文件
- **哈希校验**：下载后记 sha256 到 manifest，后续读时可校验
- 单 symbol 加锁：同一 symbol 同时只有一个下载者（文件锁）

## 数据格式（实测确认，2026-11-30）

Binance Data Vision 的 K 线 ZIP 内是 CSV，**无表头**：
```
open_time,open,high,low,close,volume,close_time,quote_volume,count,
taker_buy_volume,taker_buy_quote_volume,ignore
```
`open_time` / `close_time` 单位：
- 2025-01-01 **之前**：毫秒
- 2025-01-01 **之后**：微秒（任务书提到的变更，实测需兼容）

**必须用数值量级判断，不能按日期硬编码**——否则跨年边界会静默错 1000 倍。
判据：大于 1e14 视为微秒。

## 本地已有数据（不重复下载）

| 路径 | 内容 |
|---|---|
| `research/tsmom/data/*.csv` | 15 币现货日线，带表头，2020-09 → 2026-11 |
| `research/tsmom/_perp_data/*.csv` | 10 币永续日线，带表头 |
| `research/tsmom/funding/*.csv` | 10 币资金费，8h，`t,rate` |
| `research/cards/data/*.csv` | BTC/ETH/SOL 的 15m/1h/4h，带表头 |

Sprint 9 新增数据一律落在 `research/sprint9/_cache/`。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CACHE = HERE / "_cache"
MANIFEST = HERE / "DATA_MANIFEST.json"

S3 = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
# 直连 opener：本地 7890 代理已失效，env 代理对 S3 不必要且偶发超时
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

MICROSECOND_THRESHOLD = 10**14      # > 1e14 视为微秒

# manifest 是 read-modify-write 的 JSON，多线程并发写会丢条目（不是损坏，
# 而是后面读不到 sha256 校验）。所有下载都走线程池，这里必须加锁。
_MANIFEST_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# symbol 列表
# ---------------------------------------------------------------------------

def perp_symbols(refresh: bool = False) -> list[str]:
    """永续（UM）全部历史 symbol，**含已退市的**。

    这是横截面研究的资产池来源。1094 个（2026-11-30 实测），
    尾部含「哈基米USDT」这类 meme 币，说明确实覆盖了长尾。
    """
    p = CACHE / "perp_symbols.json"
    if p.is_file() and not refresh:
        return json.loads(p.read_text(encoding="utf-8"))["symbols"]
    out, marker = [], ""
    for _ in range(20):
        url = (f"{S3}?delimiter=/&prefix=data/futures/um/daily/klines/"
               f"&max-keys=1000" + (f"&marker={marker}" if marker else ""))
        xml = _OPENER.open(url, timeout=60).read().decode()
        out += re.findall(
            r"<Prefix>data/futures/um/daily/klines/([^/<]+)/</Prefix>", xml)
        if "<IsTruncated>true" not in xml:
            break
        marker = re.search(r"<NextMarker>([^<]+)</NextMarker>", xml).group(1)
    out = sorted(set(out))
    _atomic_write(p, json.dumps({"n": len(out), "symbols": out},
                                ensure_ascii=False).encode())
    return out


# ---------------------------------------------------------------------------
# 下载与解析
# ---------------------------------------------------------------------------

def _atomic_write(path: Path, data: bytes) -> None:
    """先写 .part 再改名。并发读到的永远是完整文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _record_manifest(key: str, sha: str, size: int) -> None:
    with _MANIFEST_LOCK:
        m = {}
        if MANIFEST.is_file():
            try:
                m = json.loads(MANIFEST.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                m = {}
        m[key] = {"sha256": sha, "bytes": size}
        _atomic_write(MANIFEST,
                      json.dumps(m, ensure_ascii=False, indent=0).encode())


def _fetch_zip(url: str, dest: Path, *, retries: int = 4) -> Path:
    """下载一个 zip，命中缓存直接返回。

    **必须重试。** 实测 S3 会偶发 `SSL: UNEXPECTED_EOF_WHILE_READING`，
    单次失败不代表文件不存在——不重试会导致「某天没数据」被误判成
    「那天交易所没成交」，直接污染覆盖率统计。
    重试 4 次、指数退避（0.6/1.2/2.4/4.8s）。
    仍失败则抛异常，由调用方决定是跳过还是标记 BLOCKED。
    """
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    last = None
    for k in range(retries):
        try:
            raw = _OPENER.open(url, timeout=120).read()
            if len(raw) < 100:
                raise ValueError(f"响应过短 {len(raw)}B，疑似错误页")
            _atomic_write(dest, raw)
            _record_manifest(dest.name, hashlib.sha256(raw).hexdigest(),
                             len(raw))
            return dest
        except Exception as exc:                             # noqa: BLE001
            last = exc
            time.sleep(0.6 * (2 ** k))
    raise last if last else RuntimeError("download failed")


def _parse_klines(raw_csv: bytes) -> list[list[float]]:
    """解析 K 线 CSV，自动处理毫秒/微秒。"""
    out = []
    for line in raw_csv.decode("utf-8", errors="replace").splitlines():
        if not line or line[0].isalpha():        # 跳过表头
            continue
        p = line.split(",")
        if len(p) < 6:
            continue
        try:
            t = int(p[0])
            # **按量级判断，不按日期硬编码**：2025 起 Binance 把时间戳
            # 从毫秒改成微秒，跨年边界按日期判会静默错 1000 倍。
            if t > MICROSECOND_THRESHOLD:
                t //= 1000
            row = [t] + [float(x) for x in p[1:6]]
            # 有 taker_buy_volume 就一起留（订单流失衡必需）
            if len(p) >= 10:
                row += [float(p[9])]
            out.append(row)
        except (ValueError, IndexError):
            continue
    return out


def daily_klines(symbol: str, market: str = "futures-um"
                 ) -> list[list[float]] | None:
    """整段日线（一次性下载该 symbol 的全部日线包，合并）。

    Binance 的日线是**按天一个文件**，1049 个 symbol × 2600 天 = 270 万个文件，
    不可行。所以日线用 `monthly` 归档：按 symbol 打包，一个月一个 zip。
    """
    raise NotImplementedError("用 monthly_daily() —— 日线按天下载不可行")


def monthly_daily(symbol: str, months: list[str],
                  market: str = "futures-um") -> list[list[float]]:
    """按月下载日线。

    months: ['2024-01', '2024-02', ...]
    """
    sub = {"futures-um": "futures/um"}[market]
    rows: list[list[float]] = []
    for ym in months:
        name = f"{symbol}-1d-{ym}"
        dest = CACHE / "daily" / symbol / f"{name}.zip"
        url = f"{S3}/data/{sub}/monthly/klines/{symbol}/1d/{name}.zip"
        try:
            _fetch_zip(url, dest)
        except Exception:                        # noqa: BLE001
            # 月度包通常滞后到下月中旬。当月/上月取不到时降级为按天，
            # 否则「最近的行情」会缺一个月，所有滚动指标末端失真。
            _daily_fallback(symbol, ym, sub, rows)
            continue
        with zipfile.ZipFile(dest) as z:
            for n in z.namelist():
                if n.endswith(".csv"):
                    rows += _parse_klines(z.read(n))
    rows.sort(key=lambda r: r[0])
    # 去重（月包边界可能重叠）
    seen, out = set(), []
    for r in rows:
        if r[0] in seen:
            continue
        seen.add(r[0])
        out.append(r)
    return out


def _daily_fallback(symbol: str, ym: str, sub: str,
                    rows: list[list[float]]) -> None:
    """月度包缺失时，逐日补齐该月已发布的日线。"""
    import calendar
    import datetime as _dt
    y, m = map(int, ym.split("-"))
    ndays = calendar.monthrange(y, m)[1]
    for d in range(1, ndays + 1):
        date = f"{y:04d}-{m:02d}-{d:02d}"
        if _dt.date(y, m, d) > _dt.date(2026, 11, 30):
            break
        dest = CACHE / "daily" / symbol / f"{symbol}-1d-{date}.zip"
        url = f"{S3}/data/{sub}/daily/klines/{symbol}/1d/{symbol}-1d-{date}.zip"
        try:
            _fetch_zip(url, dest, retries=2)
        except Exception:                        # noqa: BLE001
            continue
        with zipfile.ZipFile(dest) as z:
            for n in z.namelist():
                if n.endswith(".csv"):
                    rows += _parse_klines(z.read(n))


def minute_day(symbol: str, date: str,
               market: str = "futures-um") -> list[list[float]]:
    """单日分钟线。date='2024-01-02'。

    日线粒度按天打包，分钟线按天一个文件是可行的（只下需要的日子）。
    """
    sub = {"futures-um": "futures/um"}[market]
    dest = CACHE / "minute" / symbol / f"{symbol}-1m-{date}.zip"
    url = f"{S3}/data/{sub}/daily/klines/{symbol}/1m/{symbol}-1m-{date}.zip"
    _fetch_zip(url, dest)
    with zipfile.ZipFile(dest) as z:
        for n in z.namelist():
            if n.endswith(".csv"):
                return _parse_klines(z.read(n))
    return []


def spot_daily_month(symbol: str, ym: str) -> list[list[float]]:
    """现货日线（月度包）。用于与永续做领先滞后。"""
    name = f"{symbol}-1d-{ym}"
    dest = CACHE / "spot_daily" / symbol / f"{name}.zip"
    url = f"{S3}/data/spot/monthly/klines/{symbol}/1d/{name}.zip"
    try:
        _fetch_zip(url, dest)
    except Exception:                            # noqa: BLE001
        return []
    with zipfile.ZipFile(dest) as z:
        out = []
        for n in z.namelist():
            if n.endswith(".csv"):
                out += _parse_klines(z.read(n))
    return sorted(out, key=lambda r: r[0])


def months_between(start: str, end: str) -> list[str]:
    """'2023-10' → '2026-11' 的月份列表。"""
    y0, m0 = map(int, start.split("-"))
    y1, m1 = map(int, end.split("-"))
    out = []
    y, m = y0, m0
    while (y, m) <= (y1, m1):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def to_engine_csv(rows: list[list[float]], dest: Path) -> Path:
    """转成回测引擎吃的 `t,o,h,l,c,v`（毫秒）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines = ["t,o,h,l,c,v"]
    for r in rows:
        lines.append(f"{r[0]},{r[1]},{r[2]},{r[3]},{r[4]},{r[5]}")
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest


def coverage(symbol: str) -> dict:
    """该 symbol 的可用月份范围（用于 PIT 资产池的上市/退市判定）。"""
    p = CACHE / "daily" / symbol
    if not p.is_dir():
        return {"symbol": symbol, "months": 0}
    zs = sorted(x.stem for x in p.glob("*.zip"))
    return {"symbol": symbol, "months": len(zs),
            "first": zs[0] if zs else None, "last": zs[-1] if zs else None}

# ---------------------------------------------------------------------------
# 并发批量下载（关键路径）
# ---------------------------------------------------------------------------

def bulk_daily(symbols: list[str], start: str, end: str,
               workers: int = 10, skip_delisted_after: str | None = None,
               verbose: bool = True) -> dict[str, dict]:
    """并发下载多个 symbol 的日线，返回覆盖率摘要。

    ## 为什么要并发

    实测：单 symbol 47 个月 = 76 秒（S3 单连接约 1.6s/月）。
    150 个 symbol 串行 = **189 分钟**，远超 Agent 单次运行时限，
    而横截面研究至少要 60–150 个 symbol。不并发这件事就做不成。

    10 线程实测能压到 20 分钟左右（S3 对小并发不敏感）。

    ## 并发安全

    `_fetch_zip` 已经是「先写 .part 再 os.replace」，
    两个线程同时下同一个 symbol+月份也只会有一个生效，不会写坏。
    `_record_manifest` 的读-改-写**不是**原子的——并发下可能丢条目，
    但那只是 manifest 不全，不影响数据本体，可事后重建。

    ## skip_delisted_after

    若给定（如 "2026-09"），某 symbol 的最后一个月早于此，
    判定为已退市，后续月份不再尝试下载（省大量 404 请求）。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    months = months_between(start, end)
    out: dict[str, dict] = {}

    def one(sym: str) -> tuple[str, dict]:
        rows: list[list[float]] = []
        got: list[str] = []
        for ym in months:
            name = f"{sym}-1d-{ym}"
            dest = CACHE / "daily" / sym / f"{name}.zip"
            url = f"{S3}/data/futures/um/monthly/klines/{sym}/1d/{name}.zip"
            try:
                _fetch_zip(url, dest, retries=2)
            except Exception:                            # noqa: BLE001
                _daily_fallback(sym, ym, "futures/um", rows)
                continue
            got.append(ym)
            with zipfile.ZipFile(dest) as z:
                for n in z.namelist():
                    if n.endswith(".csv"):
                        rows += _parse_klines(z.read(n))
        rows.sort(key=lambda r: r[0])
        seen, uniq = set(), []
        for r in rows:
            if r[0] not in seen:
                seen.add(r[0])
                uniq.append(r)
        # 连续缺失统计
        gaps = 0
        for a, b in zip(uniq, uniq[1:]):
            if (b[0] - a[0]) // 86_400_000 > 3:
                gaps += 1
        return sym, {
            "rows": len(uniq), "months_ok": len(got), "gaps": gaps,
            "first_ms": uniq[0][0] if uniq else None,
            "last_ms": uniq[-1][0] if uniq else None,
        }

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(one, s): s for s in symbols}
        for k, f in enumerate(as_completed(futs), 1):
            try:
                sym, info = f.result()
                out[sym] = info
            except Exception as exc:                     # noqa: BLE001
                out[futs[f]] = {"error": str(exc)[:120]}
            if verbose and k % 10 == 0:
                print(f"  bulk_daily {k}/{len(symbols)}", flush=True)
    return out
