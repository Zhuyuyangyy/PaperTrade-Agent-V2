"""策略实验台：所有新策略族共用一套口径。

## 为什么要先搭这个

这个项目已经栽过好几次「每族各报各的数字」：

- P0-B 报配置层，P0-C 报决策层，两套样本量算法不同；
- TSMOM 组合层过 BH，但 beta 检验一跑就现原形；
- 30 卡审计里 `evaluate_net_pnl` 没有 p 值属性，BH 空跑出个假 0。

所以再加策略族之前，先把**评估口径**钉死。任何一个族都必须同时给出：

1. **净期望 + CI** —— 最基本的「赚不赚」
2. **超额 + CI** —— 扣掉「同期限持有该币」之后还剩多少
3. **BH 校正** —— 所有族、所有配置放进同一个池子做多重检验
4. **trial ledger 登记** —— 试了几次必须如实记，DSR 的分母

**第 2 条是硬要求。** 只报第 1 条的族会被视为未完成——
上涨行情里任何净多头暴露都能让第 1 条好看。

## 策略契约

一个策略族只需要提供一个函数：

    def positions_xxx(closes: list[float], **params) -> list[int]

返回与 closes 等长的序列，取值 -1/0/1。允许提前返回短序列（表示
前 N 根数据不足），由调用方补 0。

不许做的事：
- 不许看未来（`positions[i]` 只能依赖 `closes[:i+1]`）
- 不许在函数内读文件或网络
- 不许自己算手续费/滑点（那是引擎的事）
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TSMOM = ROOT / "research" / "tsmom"
for p in (str(ROOT), str(ROOT / "research" / "external"), str(TSMOM)):
    if p not in sys.path:
        sys.path.insert(0, p)

import evidence as EV          # noqa: E402
import signals as sg           # noqa: E402
from run import build_spec, run_engine, SPECS, OUT as TSMOM_OUT  # noqa: E402

DATA_DIR = TSMOM / "data"
PERP_CSV = TSMOM / "_perp_data"
FUND_DIR = TSMOM / "funding"

OUT = HERE / "_out"
SIG_DIR = HERE / "signals"

SPEC_PREFIX = "LAB_"
FEE_RATE = 0.0004


@dataclass(frozen=True)
class FamilySpec:
    """一个策略族的一次尝试。

    `params` 会进 config_hash，所以「偷偷改个参数再试一次」
    在登记簿上会留下两条不同记录——这正是我们要的。
    """
    family: str
    name: str
    fn: Callable[..., list[int]]
    params: dict
    venue: str = "spot"          # spot | futures
    funding: bool = False


@dataclass
class Attempt:
    """一次回测的完整记录。"""
    family: str
    name: str
    symbol: str
    params: dict
    fills: int = 0
    net_mean_pct: float | None = None
    net_ci: tuple[float, float] | None = None
    excess_mean_pct: float | None = None
    excess_ci: tuple[float, float] | None = None
    p_value: float | None = None
    exposure_pct: float | None = None
    avg_hold_bars: float | None = None
    bh_equiv_pct: float | None = None
    error: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()}
        for k in ("net_ci", "excess_ci"):
            if d.get(k) is not None:
                d[k] = list(d[k])
        return d


def load_candles(symbol: str, *, perp: bool = False,
                 start: str | None = None,
                 end: str | None = None) -> list[dict]:
    base = PERP_CSV if perp else DATA_DIR
    p = base / f"{symbol}.csv"
    if not p.is_file():
        return []
    cs = sg.read_candles(p)
    if start:
        cs = [c for c in cs if sg._fmt(c["t"]) >= start]
    if end:
        cs = [c for c in cs if sg._fmt(c["t"]) <= end]
    return cs


def bh_per_bar(candles: list[dict]) -> float:
    """该标的每 bar 的平均收益（算术平均，与逐笔口径一致）。"""
    if len(candles) < 3:
        return 0.0
    rs = [candles[k]["c"] / candles[k - 1]["c"] - 1.0
          for k in range(1, len(candles))]
    return sum(rs) / len(rs)


def run_attempt(spec: FamilySpec, symbol: str, candles: list[dict],
                *, folds: int = 0) -> Attempt:
    """跑一个（族, 参数, 币）组合，返回带超额的记录。

    流程与 TSMOM 主扫描完全一致，这样跨族结果可比：
    `signals → entries/exits CSV → spec JSON → 引擎 → 指标`
    """
    name = f"{SPEC_PREFIX}{spec.name}__{symbol}"
    att = Attempt(family=spec.family, name=spec.name, symbol=symbol,
                  params=dict(spec.params))
    if len(candles) < 60:
        att.error = f"candles {len(candles)} < 60"
        return att

    closes = [c["c"] for c in candles]
    try:
        pos = spec.fn(closes, **spec.params)
    except Exception as exc:                                  # noqa: BLE001
        att.error = f"positions: {type(exc).__name__}: {exc}"[:200]
        return att
    # 短序列代表「前 N 根数据不足」，补 0（空仓）
    if len(pos) < len(closes):
        pos = [0] * (len(closes) - len(pos)) + list(pos)
    pos = list(pos[:len(closes)])
    if not any(pos):
        att.error = "全零仓位（策略从未开仓）"
        return att

    ent, exi = sg.to_entries_exits(candles, pos)
    SIG_DIR.mkdir(parents=True, exist_ok=True)
    ent_p = SIG_DIR / f"{name}_entries.csv"
    exi_p = SIG_DIR / f"{name}_exits.csv"
    sg.write_csv(ent_p, ent, ["t", "side"])
    sg.write_csv(exi_p, exi, ["t", "reason"])

    # **路径必须相对 specs 目录算**。写死 `../signals/` 会让引擎去
    # research/tsmom/signals/ 找，而我们的信号落在 research/strategy_lab/signals/。
    # 用 relpath 一次算清，换目录也不用改。
    import os
    rel_ent = os.path.relpath(ent_p, SPECS).replace("\\", "/")
    rel_exi = os.path.relpath(exi_p, SPECS).replace("\\", "/")
    rel_fund = (os.path.relpath(FUND_DIR / f"{symbol}.csv", SPECS)
                .replace("\\", "/")) if spec.funding else None

    spec_json = {
        "name": name,
        "hypothesis": f"{spec.family}/{spec.name} on {symbol}",
        "source": "research/strategy_lab",
        "symbol": symbol,
        "interval": "1d",
        "venue": spec.venue,
        "fee_rate": FEE_RATE,
        "fill_model": "taker",
        "funding": spec.funding,
        "funding_path": rel_fund,
        "exit": {"timeout_bars": 100000, "exit_signals_path": rel_exi},
        "signals": {"kind": "csv", "path": rel_ent},
        "control": {"enabled": False},
        "param_grid": {"enabled": False},
        "walk_forward": {"enabled": bool(folds),
                         **({"folds": folds} if folds else {})},
        "falsify_if": {"min_fills": 10},
    }
    SPECS.mkdir(parents=True, exist_ok=True)
    sp = SPECS / f"{name}.json"
    sp.write_text(json.dumps(spec_json, ensure_ascii=False, indent=2) + "\n",
                  encoding="utf-8")

    try:
        d = run_engine(f"{name}.json", DATA_DIR / f"{symbol}.csv"
                       if not spec.venue == "futures" else
                       PERP_CSV / f"{symbol}.csv")
    except Exception as exc:                                  # noqa: BLE001
        att.error = f"engine: {str(exc)[:200]}"
        return att

    st = d["runs"]["worst_case"]["stats"]
    # **引擎的 `nets` 是小数，`mean_pct` 是百分数**（比值恰好 100）。
    # 两套单位混用是这类代码最容易出错的地方：把小数当百分数做减法，
    # 超额会凭空变成 -1.x 个点，看起来「策略全线跑输」。
    # 本实验台统一用**百分数**，读出来立刻 ×100。
    nets = [x * 100.0 for x in (st.get("nets") or [])]
    att.fills = st.get("n") or 0
    if att.fills < 2:
        att.error = "fills < 2"
        return att

    att.net_mean_pct = round(st["mean_pct"], 6)
    r_net = EV.evaluate_net_pnl(nets)
    att.net_ci = (round(r_net.ci_lo, 6), round(r_net.ci_hi, 6))

    # 超额：扣掉「同期限持有该币」
    bh = bh_per_bar(candles)
    exp = (d.get("buy_and_hold") or {}).get("exposure")
    if exp is None:
        # 引擎没给 exposure 时用 fills × 平均持仓 / 总 bar 近似不可靠，
        # 直接用 stats 里的 n 与窗口长度都不是持仓。宁可标缺失。
        att.excess_mean_pct = None
    else:
        avg_hold = exp * len(candles) / att.fills
        att.avg_hold_bars = round(avg_hold, 2)
        bh_equiv = bh * avg_hold * 100
        att.bh_equiv_pct = round(bh_equiv, 6)
        excess = [x - bh_equiv for x in nets]
        att.excess_mean_pct = round(sum(excess) / len(excess), 6)
        r_ex = EV.evaluate_net_pnl(excess)
        att.excess_ci = (round(r_ex.ci_lo, 6), round(r_ex.ci_hi, 6))
        att.p_value = round(EV.bootstrap_p_value(excess), 6)
        att.exposure_pct = round(exp * 100, 2)
    att.extra = {"by_reason": d["runs"]["worst_case"].get("by_reason")}
    return att


def summarize(attempts: list[Attempt], label: str = "") -> dict:
    """按族汇总 + 全局 BH。

    **BH 必须跨族一起做。** 如果每族各自做 BH，
    试的族越多、越容易在某一族里凑出「显著」。
    """
    ok = [a for a in attempts if a.fills > 0 and a.error == ""]
    err = [a for a in attempts if a.error]
    print("=" * 96)
    print(f"策略实验台汇总 {label}")
    print("=" * 96)
    print(f"尝试 {len(attempts)}  可比 {len(ok)}  失败/空仓 {len(err)}")
    print()

    by_fam: dict[str, list[Attempt]] = {}
    for a in ok:
        by_fam.setdefault(a.family, []).append(a)

    print(f"{'族':<22}{'配置':>6}{'中位笔数':>9}{'净均值%':>10}"
          f"{'净CI下界>0':>11}{'超额均值%':>11}{'超额CI下界>0':>13}")
    print("-" * 96)
    for fam, rs in sorted(by_fam.items()):
        ns = sorted(a.fills for a in rs)
        med = ns[len(ns) // 2]
        nm = sum(a.net_mean_pct for a in rs) / len(rs)
        n_pos = sum(1 for a in rs if a.net_ci and a.net_ci[0] > 0)
        ex_rs = [a for a in rs if a.excess_mean_pct is not None]
        em = (sum(a.excess_mean_pct for a in ex_rs) / len(ex_rs)
              if ex_rs else 0.0)
        e_pos = sum(1 for a in ex_rs if a.excess_ci and a.excess_ci[0] > 0)
        print(f"{fam:<22}{len(rs):>6}{med:>9}{nm:>+10.3f}"
              f"{n_pos:>11}{em:>+11.3f}{e_pos:>13}")
    print()

    # 全局 BH：池子里是所有族的全部配置
    #
    # **但必须先过最小样本门槛。** 第一版没设门槛，结果 440 个检验里
    # 存活的 2 个都是 n=2 笔——2 笔交易的标准误大到几乎任何区间都
    # 能「显著」，这类配置混进 BH 会污染整个分母。
    # **门槛用预注册的 `min_fills=10`，不是事后挑的数字。**
    # 我一开始写 30，虽然更严，但那是看到结果之后选的阈值——
    # 和「事后调门槛」是同一类问题。spec 里早就写了 min_fills=10，
    # 就该按 10 执行；规则先于数字存在才有意义。
    MIN_N_BH = 10
    pv = [(a, a.p_value) for a in ok
          if a.p_value is not None and a.fills >= MIN_N_BH]
    n_excluded = sum(1 for a in ok
                     if a.p_value is not None and a.fills < MIN_N_BH)
    if n_excluded:
        print(f"BH 池已排除 {n_excluded} 个 n<{MIN_N_BH} 的配置"
              f"（样本太少，标准误过大，不允许参与判据）")
    if pv:
        rejected, cut = EV.benjamini_hochberg([p for _, p in pv], fdr=0.05)
        surv = [a for (a, _), ok_ in zip(pv, rejected) if ok_]
        print(f"全局 BH（{len(pv)} 个检验，n>={MIN_N_BH}，"
              f"阈值 p<={cut:.5f}）：**存活 {len(surv)}**")
        for a in sorted(surv, key=lambda x: -(x.excess_mean_pct or 0))[:10]:
            print(f"  {a.family:<18}{a.name:<20}{a.symbol:<10}"
                  f"n={a.fills:>4} 超额{a.excess_mean_pct:>+8.3f} "
                  f"CI[{a.excess_ci[0]:+.3f},{a.excess_ci[1]:+.3f}]")
        if not surv:
            print("  → 没有任何配置在扣掉同期限持有后还能显著为正。")
    print()

    return {
        "label": label, "n_attempts": len(attempts), "n_ok": len(ok),
        "n_error": len(err),
        "by_family": {f: {"n": len(rs),
                          "net_pos": sum(1 for a in rs
                                         if a.net_ci and a.net_ci[0] > 0),
                          "excess_pos": sum(1 for a in rs
                                            if a.excess_ci
                                            and a.excess_ci[0] > 0)}
                      for f, rs in by_fam.items()},
        "bh_survivors": [a.to_dict() for a in (surv if pv else [])],
        "attempts": [a.to_dict() for a in attempts],
    }
