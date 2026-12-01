"""建立「每个 symbol 有哪些月度日线包」的索引。

## 为什么要单独做这一步

`data.py:monthly_daily()` 在月度包缺失时会降级逐日下载（`_daily_fallback`）。
对**已退市**的 symbol，这是灾难：一个 symbol 47 个月里有 40 个月没有数据，
每个缺失月要打 30 次请求 → 单个 symbol 1200 次请求，且全部 404 重试。

所以先花 1 次请求/symbol 把 S3 上的月包清单列出来，只下真实存在的月。
这同时给出**上市月 / 退市月**的精确证据——这是 PIT 资产池的基础，
也是「不能用今天还在交易的名单回溯建池」这条约束唯一可靠的落地方式。

输出：`_cache/xsec_daily/_month_index.json`
    {"SYMBOL": ["2023-01", "2023-02", ...], ...}
"""

from __future__ import annotations

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))          # research/sprint9 → 可 import data
import data as D                                     # noqa: E402

OUT = D.CACHE / "xsec_daily" / "_month_index.json"


def list_months(sym: str) -> tuple[str, list[str]]:
    """列出一个 symbol 在 S3 上存在的 1d 月包月份。"""
    pref = f"data/futures/um/monthly/klines/{sym}/1d/{sym}-1d-"
    pat = re.compile(re.escape(pref) + r"(\d{4}-\d{2})\.zip")
    keys: list[str] = []
    marker = ""
    for _ in range(10):                              # 一个 symbol 最多 200 个月，2 页够
        url = (f"{D.S3}?delimiter=/&prefix={pref}&max-keys=1000"
               + (f"&marker={marker}" if marker else ""))
        try:
            xml = D._OPENER.open(url, timeout=60).read().decode()
        except Exception:                            # noqa: BLE001
            return sym, keys                         # 失败就返回已有的，由调用方标 BLOCKED
        keys += sorted(set(pat.findall(xml)))
        if "<IsTruncated>true" not in xml:
            break
        m = re.search(r"<NextMarker>([^<]+)</NextMarker>", xml)
        if not m:
            break
        marker = m.group(1)
    return sym, sorted(set(keys))


def main() -> None:
    syms = D.perp_symbols()
    if OUT.is_file():
        idx = json.loads(OUT.read_text(encoding="utf-8"))
    else:
        idx = {}
    todo = [s for s in syms if s not in idx]
    print(f"总 symbol {len(syms)}，已索引 {len(idx)}，待索引 {len(todo)}")
    done = 0
    with ThreadPoolExecutor(max_workers=16) as ex:
        for sym, months in ex.map(list_months, todo):
            idx[sym] = months
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{len(todo)}")
                D._atomic_write(OUT, json.dumps(idx, ensure_ascii=False).encode())
    D._atomic_write(OUT, json.dumps(idx, ensure_ascii=False).encode())
    n_empty = sum(1 for v in idx.values() if not v)
    print(f"完成：{len(idx)} 个 symbol，其中 {n_empty} 个无月包")


if __name__ == "__main__":
    main()
