"""TSMOM strict 口径全量重跑 —— 带试验登记簿。

## 为什么单独写一个驱动，而不是改 scan.py

`scan.py` 的输出路径写死为 `_out/scan_results.json`。
直接跑会**覆盖旧口径结果**，而新旧对照正是这次重跑的核心交付。
所以这里复用同样的配置清单与 `build_spec → run_engine`，
但写到 `_out/scan_results_strict.json`。

**还有一个更隐蔽的覆盖点**：`run_engine()` 会把每个配置的引擎 JSON
写到 `_out/<spec_name>.json`，文件名与口径无关。strict 重跑会逐个覆盖
旧文件。开跑前必须先把 `_out/*.json` 备份到 `_out_baseline/`：
本轮已备份 357 个 JSON / 19MB。没有这一步，新旧对照就只能靠
`scan_results.json` 的汇总，拿不到逐笔与逐配置细节。

## 三次机会原则

每个配置只跑一次。失败就登记 `INVALID` 并保留原因，
**不自动重试、不换个参数再试**——那会让 trial ledger 的试验次数失真，
DSR 的分母就废了。网络/IO 这种非策略错误可以重试，但必须记账。

## 用法

```bash
python research/tsmom/strict_rerun.py --limit 6     # 小规模验证
python research/tsmom/strict_rerun.py               # 全量 300 配置 + 48 对照
```

对照组的重跑复用 `fair_control.py` 的入口，由它自己的登记逻辑处理；
本驱动只管 300 个主配置。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(HERE), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import signals as sg                      # noqa: E402
from run import build_spec, digest, run_engine, OUT   # noqa: E402
import scan                                # noqa: E402
from research.trial_ledger import (        # noqa: E402
    TrialBudget, TrialLedger, TrialRecord, make_trial_id,
    sha256_file, sha256_obj,
)

LEDGER = ROOT / "reports" / "trial_ledger.jsonl"
OUT_STRICT = HERE / "_out" / "scan_results_strict.json"
HYPOTHESIS = "HYP-TSMOM-STRICT"
FAMILY = "directional_tsmom"
TRIAL_BUDGET = 400          # 300 配置 + 余量；对照组另计


def enumerate_configs() -> list[dict]:
    """与 scan.py 完全相同的配置清单，顺序也一致。

    配置清单在跑之前固定。跑完再回头加配置，就是数据窥探。
    """
    out = []
    for sym in scan.SYMBOLS:
        p = HERE / "data" / f"{sym}.csv"
        if not p.is_file():
            continue
        for lb in scan.LOOKBACKS:
            for variant, extra in (("tsmom", {}), ("tsmom_long", {}),
                                   ("tsmom_short", {})):
                out.append({"symbol": sym, "variant": variant,
                            "lookback": lb, "extra": extra,
                            "candles": str(p)})
            for thr in scan.RISKADJ_THR:
                out.append({"symbol": sym, "variant": "riskadj",
                            "lookback": lb, "extra": {"thr": thr},
                            "candles": str(p)})
        for ma in scan.REGIME_MA:
            for lb in scan.LOOKBACKS:
                out.append({"symbol": sym, "variant": "regime",
                            "lookback": lb, "extra": {"ma": ma},
                            "candles": str(p)})
    return out


def run_one(cfg: dict, ledger: TrialLedger, budget: TrialBudget,
            data_hash: str, code_sha: str) -> dict:
    """跑一个配置，先登记后执行。"""
    sym, variant, lb = cfg["symbol"], cfg["variant"], cfg["lookback"]
    extra = cfg["extra"]
    name = f"{sym}__{variant}__{lb}" + "".join(
        f"__{k}{v}" for k, v in extra.items())
    cfg_hash = sha256_obj({k: v for k, v in cfg.items() if k != "candles"})
    tid = make_trial_id(name, cfg_hash, data_hash, seed=42)

    ledger.register(TrialRecord(
        trial_id=tid, candidate_id=name, strategy_family=FAMILY,
        config_hash=cfg_hash, data_hash=data_hash, code_sha=code_sha,
        cost_model="fee4bps_taker_strict_exit", random_seed=42,
    ), budget)

    try:
        meta = sg.build(sym, variant, lb, offset_start=scan.START,
                        offset_end=scan.END)
        build_spec(
            name, sym,
            "../" + meta["entries_path"].replace("\\", "/"),
            "../" + meta["exits_path"].replace("\\", "/"),
            hypothesis=f"{sym} 日线 {variant} 回看{lb} [STRICT]",
            folds=scan.FOLDS, grid=False,
        )
        d = run_engine(f"{name}.json", Path(cfg["candles"]))
        g = digest(d, variant)
        g.update(extra)
        g["variant"] = variant
        g["lookback"] = lb
        g["trial_id"] = tid
        g["signal_meta"] = {k: meta[k] for k in
                            ("n_bars", "n_entries", "long_entries",
                             "short_entries", "in_market_pct")}
        ledger.complete(tid, "PASS" if g.get("fills", 0) >= 30
                        else "INCONCLUSIVE", n_trades=g.get("fills", 0),
                        net_expectancy=g.get("net_mean_pct"),
                        reason="strict exit; fills<30" if g.get("fills", 0) < 30
                        else "")
        return g
    except Exception as exc:                                  # noqa: BLE001
        # 失败也要留档。INVALID 必须写原因，不能伪装成 FAIL。
        ledger.complete(tid, "INVALID", reason=str(exc)[:300])
        return {"name": name, "symbol": sym, "variant": variant,
                "lookback": lb, "trial_id": tid,
                "error": str(exc)[:400], **extra}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    # **开跑前硬检查基线备份。** run_engine 会按 spec 名覆盖 _out/*.json，
    # 没有备份就跑，等于把旧口径证据就地销毁——而这次重跑的唯一目的
    # 就是新旧对照。宁可不跑，也不能跑完发现没法比。
    backup = HERE / "_out_baseline"
    n_backup = len(list(backup.glob("*.json"))) if backup.exists() else 0
    if n_backup < 300:
        print(f"拒绝开跑：基线只备份了 {n_backup} 个 JSON，需要 >= 300。")
        print("先执行：mkdir -p research/tsmom/_out_baseline && "
              "cp research/tsmom/_out/*.json research/tsmom/_out_baseline/")
        return 1

    cfg_list = enumerate_configs()
    if args.limit:
        cfg_list = cfg_list[:args.limit]

    engine_py = ROOT / "skill" / "strategy-falsifier" / "agensi" \
        / "scripts" / "verify.py"
    code_sha = sha256_file(engine_py)
    all_candles = sorted({c["candles"] for c in cfg_list})
    data_hash = sha256_obj({p: sha256_file(p) for p in all_candles})

    ledger = TrialLedger(LEDGER)
    budget = TrialBudget(HYPOTHESIS, FAMILY, TRIAL_BUDGET,
                         data_hash, sha256_obj({"strict_exit": True}))
    # 已登记过同样的预算就不重复登记（重跑补失败点时有用）
    if not any(b.hypothesis_id == HYPOTHESIS for b in ledger.budgets()):
        ledger.register_budget(budget)

    print("=" * 88)
    print("TSMOM strict 口径重跑（退出延后一根 + 强平）")
    print("=" * 88)
    print(f"配置 {len(cfg_list)} 个  engine_sha={code_sha[:20]}")
    print(f"data_hash={data_hash[:20]}  ledger={LEDGER}")
    print()

    t0 = time.time()
    rows = []
    for k, cfg in enumerate(cfg_list, 1):
        rows.append(run_one(cfg, ledger, budget, data_hash, code_sha))
        if k % 25 == 0 or k == len(cfg_list):
            print(f"  {k}/{len(cfg_list)}  耗时 {time.time()-t0:.0f}s", flush=True)

    # **小规模验证不许覆盖全量结果。** 之前 --limit 3 直接写过
    # scan_results_strict.json，把 300 条全量结果冲成 3 条，
    # 而 trial ledger 仍显示 306 次试验——数据对不上了。
    dest = OUT_STRICT if not args.limit else \
        HERE / "_out" / "scan_results_strict_smoke.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps(rows, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8")

    print()
    n_ok = sum(1 for r in rows if not r.get("error"))
    n_err = len(rows) - n_ok
    print(f"写出 {dest}  ({len(rows)} 条，成功 {n_ok}，失败 {n_err})")
    print(f"耗时 {time.time()-t0:.0f}s")
    print(f"trial ledger 最终状态：{len(ledger.final_status())} 次试验")
    return 0 if n_err == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())