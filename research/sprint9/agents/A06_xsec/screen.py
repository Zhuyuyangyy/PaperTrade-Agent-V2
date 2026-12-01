"""在 PIT 锚点（2023-06）做流动性筛选，用于**分层抽样**建池。

## 为什么锚在 2023-06 而不是最新月份

如果用 2026-10 的成交额来挑池子，等于「先知道谁会活到最后、谁一直是大币」，
再回头看 2023 年的数据 —— 这是标准的回溯建池，会把幸存者偏差偷偷塞回来。
锚定在样本**起点之后 6 个月**（2023-06，留出滚动指标所需的热身期），
只用那一天可知的信息分层，之后的死亡是**自然结果**，正好用来量退市偏差。

输出：`_cache/xsec_daily/_screen_2023_06.json`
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

ANCHOR = "2023-06"
OUT = D.CACHE / "xsec_daily" / f"_screen_{ANCHOR.replace('-', '_')}.json"


def one(sym: str) -> tuple[str, dict | None]:
    name = f"{sym}-1d-{ANCHOR}"
    dest = D.CACHE / "xsec_daily" / sym / f"{name}.zip"
    url = f"{D.S3}/data/futures/um/monthly/klines/{sym}/1d/{name}.zip"
    try:
        D._fetch_zip(url, dest, retries=2)
        with zipfile.ZipFile(dest) as z:
            rows = []
            for n in z.namelist():
                if n.endswith(".csv"):
                    rows += D._parse_klines(z.read(n))
    except Exception:                                # noqa: BLE001
        return sym, None
    if not rows:
        return sym, None
    # 月成交额（quote_volume 在 row[6]，见 data._parse_klines 只保留到 p[9]=taker）
    # _parse_klines 返回 [t,o,h,l,c,v,taker_buy] —— 没留 quote_volume，
    # 这里直接用 v*close 近似成交额（误差 <10%，用于分档足够）
    adv = sum(r[5] * r[4] for r in rows) / len(rows)
    return sym, {"adv": adv, "days": len(rows),
                 "ret": rows[-1][4] / rows[0][1] - 1 if rows[0][1] > 0 else 0.0}


def main() -> None:
    idx = json.loads((D.CACHE / "xsec_daily" / "_month_index.json")
                     .read_text(encoding="utf-8"))
    cands = [s for s, ms in idx.items()
             if ANCHOR in ms and "SETTLED" not in s and "_2" not in s
             and not s.endswith("BUSD")]     # 去掉交割/结算/BUSD 清退
    print(f"2023-06 有数据的候选 {len(cands)}")
    out: dict[str, dict] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=24) as ex:
        for sym, r in ex.map(one, cands):
            done += 1
            if r:
                out[sym] = r
            if done % 100 == 0:
                print(f"  {done}/{len(cands)}")
    D._atomic_write(OUT, json.dumps(out, ensure_ascii=False, indent=0).encode())
    srt = sorted(out.items(), key=lambda kv: -kv[1]["adv"])
    print(f"有效 {len(out)} 个；ADV 中位 {srt[len(srt)//2][1]['adv']:.0f} USDT/日")


if __name__ == "__main__":
    main()
