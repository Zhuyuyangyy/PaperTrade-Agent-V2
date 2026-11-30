"""资金费 A/B：同一段永续行情，funding 关 vs 开。

## 为什么必须换永续 K 线

`research/verify/spec.py:226` 有一条硬约束：
`funding=True` 要求 `venue == "futures"`，因为**现货没有资金费**。
之前主扫描用现货 K 线 + `venue="spot"` + `funding=False` 是自洽的，
但那样永远回答不了「计入资金费后 TSMOM 还剩多少」。

要回答这个问题，价格序列本身必须是永续——而不是拿现货价格配永续资金费，
那正是本轮刚修掉的混合声明。

## 设计与主扫描的区别（必须写清楚，不然会误读）

| | 主扫描 | 本实验 |
|---|---|---|
| 价格 | 现货日线 | **永续日线** |
| 窗口 | 2020-09 → 2026-11（6.2 年） | **2023-10 → 2026-11（3.1 年）** |
| venue | spot | futures |
| funding | False（现货无资金费） | **A/B 各跑一遍** |

**结论不能和主扫描的 300 配置结果直接比**——窗口和标的不同。
本实验唯一要回答的是：**在同一批信号上，加资金费会把净期望削掉多少。**

## 为什么这样设计是对的

两臂共享完全相同的价格、信号、成交时点、成本，唯一差别是资金费。
差值就是资金费的净影响，不掺任何其他变量。

如果改用「现货结果 − 永续结果」，那会同时混入窗口差异、价格差异、
样本量差异，什么都说明不了。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(HERE), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import signals as sg                      # noqa: E402
from run import OUT, run_engine           # noqa: E402
import scan                               # noqa: E402

PERP_DIR = ROOT / "research" / "lite" / "data" / "perp1d"
FUND_DIR = HERE / "funding"
PERP_CSV = HERE / "_perp_data"
# run_engine() 固定从 specs/ 读，所以 A/B 的 spec 也写这里；
# `AB_` 前缀保证不与主扫描的 300 个 spec 撞名。
SPECS = HERE / "specs"

# 永续数据覆盖窗口（与 research/lite/cross_section.py 一致）
START = "2023-10-01"
END = "2026-11-24"

# 10 币：现货/永续/funding 三者齐备的交集
SYMBOLS = ["ADAUSDT", "BCHUSDT", "BNBUSDT", "BTCUSDT", "DOGEUSDT",
           "ETHUSDT", "LINKUSDT", "LTCUSDT", "SOLUSDT", "XRPUSDT"]


def convert_perp(sym: str) -> Path:
    """把 `perp1d/<sym>_1d.jsonl` 转成引擎吃的 CSV（t,o,h,l,c,v）。

    Binance 原始字段顺序：`[openTime, o, h, l, c, v, closeTime, ...]`。
    已经是字符串，直接搬运，不做浮点中转——避免精度丢失。
    文件已存在就复用（幂等）。
    """
    dst = PERP_CSV / f"{sym}.csv"
    if dst.is_file() and dst.stat().st_size > 0:
        return dst
    src = PERP_DIR / f"{sym}_1d.jsonl"
    if not src.is_file():
        raise FileNotFoundError(f"缺永续数据：{src}")
    PERP_CSV.mkdir(parents=True, exist_ok=True)
    lines = ["t,o,h,l,c,v"]
    for raw in src.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        r = json.loads(raw)["r"]
        lines.append(f"{r[0]},{r[1]},{r[2]},{r[3]},{r[4]},{r[5]}")
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst


def build_spec(sym: str, variant: str, lb: int, extra: dict, *,
               funding: bool, name: str) -> Path:
    """生成 A/B 用的 spec。

    `venue="futures"` 是**必须**的：spec.py 会拒绝现货开资金费，
    而这个实验的价格序列确实来自永续合约。
    """
    meta = sg.build(sym, variant, lb, offset_start=START, offset_end=END,
                    data_dir=PERP_CSV, **extra)
    spec = {
        "name": name,
        "hypothesis": f"{sym} 永续日线 {variant} 回看{lb} · funding={funding}",
        "source": "币安 USDT 永续日线 + 资金费历史 · 本仓库自建样本",
        "symbol": sym,
        "interval": "1d",
        "venue": "futures",
        "fee_rate": 0.0004,
        "fill_model": "taker",
        "funding": funding,
        # 相对 specs/ 目录：specs/ → research/tsmom/funding/
        "funding_path": f"../funding/{sym}.csv" if funding else None,
        "exit": {"timeout_bars": 100000,
                 "exit_signals_path":
                     "../" + meta["exits_path"].replace("\\", "/")},
        "signals": {"kind": "csv",
                    "path": "../" + meta["entries_path"].replace("\\", "/")},
        "control": {"enabled": False},
        "param_grid": {"enabled": False},
        "walk_forward": {"enabled": False},
        "falsify_if": {"min_fills": 10},
    }
    SPECS.mkdir(parents=True, exist_ok=True)
    p = SPECS / f"{name}.json"
    p.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n",
                 encoding="utf-8")
    return p


def configs() -> list[dict]:
    """与主扫描同构的 30 组参数，只是换到永续窗口。"""
    out = []
    for lb in scan.LOOKBACKS:
        for variant, extra in (("tsmom", {}), ("tsmom_long", {}),
                               ("tsmom_short", {})):
            out.append({"variant": variant, "lookback": lb, "extra": extra})
        for thr in scan.RISKADJ_THR:
            out.append({"variant": "riskadj", "lookback": lb,
                        "extra": {"thr": thr}})
    for ma in scan.REGIME_MA:
        for lb in scan.LOOKBACKS:
            out.append({"variant": "regime", "lookback": lb,
                        "extra": {"ma": ma}})
    return out


def main() -> int:
    rows = []
    total = len(SYMBOLS) * len(configs()) * 2
    done = 0
    print("=" * 92)
    print("资金费 A/B：永续日线 · funding 关 vs 开 · 同一批信号")
    print("=" * 92)
    print(f"窗口 {START} → {END}   币 {len(SYMBOLS)}   配置 "
          f"{len(configs())}   共 {total} 次回测")
    print()

    for sym in SYMBOLS:
        try:
            convert_perp(sym)
        except FileNotFoundError as exc:
            print(f"[跳过] {sym}: {exc}")
            continue
        if not (FUND_DIR / f"{sym}.csv").is_file():
            print(f"[跳过] {sym}: 缺 funding")
            continue

        for cfg in configs():
            v, lb, ex = cfg["variant"], cfg["lookback"], cfg["extra"]
            tag = f"{sym}__{v}__{lb}" + "".join(f"__{k}{val}"
                                                for k, val in ex.items())
            rec = {"symbol": sym, "variant": v, "lookback": lb, **ex}
            for funding in (False, True):
                name = f"AB_{tag}__f{int(funding)}"
                try:
                    build_spec(sym, v, lb, ex, funding=funding, name=name)
                    d = run_engine(f"{name}.json", PERP_CSV / f"{sym}.csv")
                    st = d["runs"]["worst_case"]["stats"]
                    rec["net_off" if not funding else "net_on"] = st.get(
                        "mean_pct")
                    rec["fills_off" if not funding else "fills_on"] = st.get(
                        "n")
                    if funding:
                        rec["funding_sum_pct"] = sum(
                            (d["runs"]["worst_case"].get("funding_pcts") or []))
                except Exception as exc:                        # noqa: BLE001
                    rec["error"] = str(exc)[:200]
                done += 1
            if "net_on" in rec and "net_off" in rec:
                rec["delta"] = rec["net_on"] - rec["net_off"]
            rows.append(rec)
        print(f"  [{sym}] 完成  累计 {done}/{total}", flush=True)

    OUT.mkdir(parents=True, exist_ok=True)
    dest = OUT / "funding_ab.json"
    dest.write_text(json.dumps(rows, ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")

    ok = [r for r in rows if "delta" in r]
    print()
    print("=" * 92)
    print("结果")
    print("=" * 92)
    print(f"可比配置 {len(ok)} / {len(rows)}（失败 {len(rows)-len(ok)}）")
    if ok:
        ds = [r["delta"] for r in ok]
        print(f"资金费影响：均值 {sum(ds)/len(ds):+.4f} 个百分点/笔  "
              f"中位 {sorted(ds)[len(ds)//2]:+.4f}")
        print(f"被削弱的配置 {sum(1 for d in ds if d < 0)}/{len(ds)}")
        print(f"关 funding 时正期望 {sum(1 for r in ok if (r['net_off'] or 0) > 0)}"
              f" → 开 funding 后 {sum(1 for r in ok if (r['net_on'] or 0) > 0)}")
        print()
        print("影响最大的 8 个：")
        for r in sorted(ok, key=lambda x: x["delta"])[:8]:
            print(f"  {r['symbol']:<10}{r['variant']:<13}{r['lookback']:>3}  "
                  f"{r['net_off']:>+8.3f} → {r['net_on']:>+8.3f}  "
                  f"({r['delta']:>+7.3f})")
    print()
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())