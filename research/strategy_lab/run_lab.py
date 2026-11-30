"""跑遍所有 `fam_*.py` 里的策略族，一次性给出统一口径的结果。

用法：

    python -m research.strategy_lab.run_lab              # 全部族
    python -m research.strategy_lab.run_lab --only carry # 只跑某族

**所有族的结果放进同一个 BH 池。** 这一点不可协商：
每族各自做多重检验，等于把「试了多少次」的分母拆小，
试的族越多越容易凑出显著。

新增一族只要放一个 `fam_xxx.py`，里面导出
`FAMILY = "xxx"` 和 `specs() -> list[FamilySpec]`。
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(ROOT), str(ROOT / "research" / "external"),
          str(ROOT / "research" / "tsmom")):
    if p not in sys.path:
        sys.path.insert(0, p)

from research.strategy_lab.core import (      # noqa: E402
    Attempt, FamilySpec, OUT, load_candles, run_attempt, summarize,
)

OUT.mkdir(parents=True, exist_ok=True)


def discover() -> list[str]:
    """找所有 fam_*.py（排除 __init__）。"""
    return sorted(p.stem for p in HERE.glob("fam_*.py")
                  if not p.stem.endswith("__"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑名字含该子串的族")
    ap.add_argument("--symbols", nargs="*", default=None)
    args = ap.parse_args()

    mods = discover()
    if args.only:
        mods = [m for m in mods if args.only in m]
    if not mods:
        print("没有找到 fam_*.py")
        return 1

    all_attempts: list[Attempt] = []
    print("=" * 96)
    print("策略实验台")
    print("=" * 96)
    print(f"发现 {len(mods)} 个族模块：{mods}")
    print()

    for mname in mods:
        mod = importlib.import_module(f"research.strategy_lab.{mname}")
        family = getattr(mod, "FAMILY", mname.replace("fam_", ""))
        specs: list[FamilySpec] = mod.specs()
        symbols = args.symbols or getattr(mod, "SYMBOLS", None)
        if not symbols:
            print(f"[跳过] {mname}: 没有 SYMBOLS")
            continue
        print(f"--- {family}: {len(specs)} 组参数 × {len(symbols)} 币 "
              f"= {len(specs) * len(symbols)} 次 ---")
        for spec in specs:
            perp = spec.venue == "futures"
            for sym in symbols:
                candles = load_candles(sym, perp=perp,
                                       start=getattr(mod, "START", None),
                                       end=getattr(mod, "END", None))
                if not candles:
                    continue
                a = run_attempt(spec, sym, candles)
                all_attempts.append(a)
        n_ok = sum(1 for a in all_attempts if a.fills > 0 and not a.error)
        print(f"    累计可比 {n_ok}/{len(all_attempts)}", flush=True)
        print()

    summary = summarize(all_attempts, label="（全部族）")
    dest = OUT / "lab_summary.json"
    dest.write_text(json.dumps(summary, ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
