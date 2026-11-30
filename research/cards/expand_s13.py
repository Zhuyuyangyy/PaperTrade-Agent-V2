"""S13 扩样本：把唯一「差一点」的卡放到更多币、更多周期上重测。

## 为什么只扩 S13

`CARDS_BETA_AUDIT.md` 的结论：30 张卡里只有 5 张出现过正超额，
其中唯一值得注意的是 S13（SOW + LPSY）：

    4h ETHUSDT, vol_z=1.5:  净 +5.316%  超额 +4.328%  CI[-0.129, +9.560]

**区间下界差 0.129 个点。** n=23，判不了。

## 扩样本的正确方式

不是调参数。调参数会让「试了几次」继续膨胀，而且是在同一段数据上
反复搜——那正是数据窥探。

正确方式是**在没看过的样本上重测同一组参数**：
- 币种：原来只有 BTC/ETH/SOL，扩展到全部有数据的币
- 周期：原来只有 4h，扩展到 1h / 15m（不同周期是不同的样本，
  但要注意它们高度相关，不能当独立样本累加）

## 多重检验的处理

扩到 15 币 × 3 周期 × 2 参数 = 90 个配置。全部进**同一个 BH 池**。
如果 S13 真的有 alpha，应该在扩样本后还能过；如果过不了，
就说明原来那个 +4.33 是 n=23 的运气。

**不接受「换个子集再报」这种操作。** 所有 90 个结果一起报。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(ROOT), str(ROOT / "research" / "external")):
    if p not in sys.path:
        sys.path.insert(0, p)

import evidence as EV      # noqa: E402
import engine as E         # noqa: E402
import runner as R         # noqa: E402
import signals_more as M   # noqa: E402

OUT = HERE / "_out"
DATA = HERE / "data"
TF_LIST = ("4h", "1h", "15m")
VOL_Z = (1.0, 1.5)
CARD = "S13"
BAR_HOURS = {"4h": 4.0, "1h": 1.0, "15m": 0.25}
MAX_HOLD = 60


def symbols_for(tf: str) -> list[str]:
    return sorted(p.stem.replace(f"_{tf}", "")
                  for p in DATA.glob(f"*_{tf}.csv"))


def read_candles(path: Path) -> list[dict]:
    """读卡引擎格式的 K 线（t,o,h,l,c,v，t 为毫秒）。"""
    out = []
    with path.open(encoding="utf-8") as fh:
        next(fh, None)
        for line in fh:
            parts = line.strip().split(",")
            if len(parts) < 6:
                continue
            try:
                out.append({"t": int(parts[0]), "o": float(parts[1]),
                            "h": float(parts[2]), "l": float(parts[3]),
                            "c": float(parts[4]), "v": float(parts[5])})
            except ValueError:
                continue
    return out


def bh_per_bar(candles: list[dict]) -> float:
    if len(candles) < 3:
        return 0.0
    rs = [candles[k]["c"] / candles[k - 1]["c"] - 1.0
          for k in range(1, len(candles))]
    return sum(rs) / len(rs)


def run_one(tf: str, sym: str, vol_z: float) -> dict:
    p = DATA / f"{sym}_{tf}.csv"
    candles = read_candles(p)
    rec = {"tf": tf, "symbol": sym, "vol_z": vol_z, "card": CARD}
    if len(candles) < 60:
        rec["error"] = f"bars {len(candles)} < 60"
        return rec
    # 卡的工厂签名是 `factory(cache, params) -> signal_fn(i, ctx)`，
    # 不是 `f(candles, **params)`。第一次写错成后者，
    # 引擎调用时把 i 当成了 closes 传进去，报 unexpected keyword 'i'。
    cache = R.Cache(candles, left=5, right=5)
    try:
        fn = M.s13_sow_lpsy(cache, vol_z=vol_z)
    except Exception as exc:                                  # noqa: BLE001
        rec["error"] = f"signal build: {type(exc).__name__}: {exc}"[:150]
        return rec
    try:
        res = E.run(candles, card=CARD, symbol=sym, timeframe=tf,
                    params={"vol_z": vol_z}, signal_fn=fn,
                    bar_hours=BAR_HOURS[tf], max_hold_bars=MAX_HOLD)
    except AssertionError as exc:
        rec["error"] = f"EXEC: {str(exc)[:150]}"
        return rec
    if res.n_trades < 2:
        rec["error"] = "trades < 2"
        return rec

    nets = [t.net_pct for t in res.trades]
    n = len(nets)
    rec["n"] = n
    rec["net_mean_pct"] = round(sum(nets) / n, 6)
    r_net = EV.evaluate_net_pnl(nets)
    rec["net_ci"] = [round(r_net.ci_lo, 6), round(r_net.ci_hi, 6)]

    # 超额：扣掉同期限持有
    holds = [t.exit_i - t.entry_i for t in res.trades]
    avg_hold = sum(holds) / len(holds)
    bh = bh_per_bar(candles) * avg_hold * 100
    rec["avg_hold_bars"] = round(avg_hold, 2)
    rec["bh_equiv_pct"] = round(bh, 6)
    excess = [x - bh for x in nets]
    rec["excess_mean_pct"] = round(sum(excess) / len(excess), 6)
    r_ex = EV.evaluate_net_pnl(excess)
    rec["excess_ci"] = [round(r_ex.ci_lo, 6), round(r_ex.ci_hi, 6)]
    rec["p_value"] = round(EV.bootstrap_p_value(excess), 6)
    rec["exposure_pct"] = round(res.summary().get("exposure_pct", 0.0), 2)
    return rec


def main() -> int:
    rows = []
    for tf in TF_LIST:
        syms = symbols_for(tf)
        for sym in syms:
            for vz in VOL_Z:
                rows.append(run_one(tf, sym, vz))
        print(f"[{tf}] {len(syms)} 币 × {len(VOL_Z)} 参数 完成", flush=True)

    ok = [r for r in rows if r.get("n")]
    err = [r for r in rows if r.get("error")]

    print()
    print("=" * 92)
    print("S13 扩样本结果")
    print("=" * 92)
    print(f"尝试 {len(rows)}  可比 {len(ok)}  失败/空仓 {len(err)}")
    print()

    print(f"{'周期':<6}{'配置':>6}{'中位笔数':>9}{'净均值%':>10}"
          f"{'净CI下界>0':>11}{'超额均值%':>11}{'超额CI下界>0':>13}")
    print("-" * 92)
    for tf in TF_LIST:
        rs = [r for r in ok if r["tf"] == tf]
        if not rs:
            continue
        ns = sorted(r["n"] for r in rs)
        nm = sum(r["net_mean_pct"] for r in rs) / len(rs)
        npos = sum(1 for r in rs if r["net_ci"][0] > 0)
        em = sum(r["excess_mean_pct"] for r in rs) / len(rs)
        epos = sum(1 for r in rs if r["excess_ci"][0] > 0)
        print(f"{tf:<6}{len(rs):>6}{ns[len(ns)//2]:>9}{nm:>+10.3f}"
              f"{npos:>11}{em:>+11.3f}{epos:>13}")
    print()

    # 原来那两个配置在新样本里的位置
    print("原配置复核（4h ETHUSDT，就是那个 +4.328%）：")
    for r in ok:
        if r["tf"] == "4h" and r["symbol"] == "ETHUSDT":
            print(f"  vol_z={r['vol_z']}  n={r['n']:>3}  净{r['net_mean_pct']:>+8.3f}"
                  f"  超额{r['excess_mean_pct']:>+8.3f}  "
                  f"CI[{r['excess_ci'][0]:+.3f},{r['excess_ci'][1]:+.3f}]  "
                  f"p={r['p_value']}")
    print()

    # 全局 BH：90 个配置一个池子
    pv = [r["p_value"] for r in ok]
    if pv:
        rejected, cut = EV.benjamini_hochberg(pv, fdr=0.05)
        surv = [r for r, k in zip(ok, rejected) if k]
        print(f"全局 BH（{len(pv)} 个检验，阈值 p<={cut:.5f}）：存活 {len(surv)}")
        for r in sorted(surv, key=lambda x: -x["excess_mean_pct"])[:12]:
            print(f"  {r['tf']:<5}{r['symbol']:<10}vz={r['vol_z']}  "
                  f"n={r['n']:>3}  超额{r['excess_mean_pct']:>+8.3f}  "
                  f"CI[{r['excess_ci'][0]:+.3f},{r['excess_ci'][1]:+.3f}]")
        if not surv:
            print("  → **S13 扩样本后一个都没活下来。**")
            print("  原 +4.328% 是 n=23 的运气，不是 alpha。")
    print()

    dest = OUT / "expand_s13.json"
    dest.write_text(json.dumps(rows, ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())