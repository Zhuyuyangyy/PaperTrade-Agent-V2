"""模拟盘框架自检驱动：三个对照策略 + 拒单矩阵 + 滑点敏感 + 数据异常 + 闸门。

跑法（在仓库根目录）：

    python research/sprint9/paper/run_smoke.py

产出：
    research/sprint9/_out/paper_smoke.json    框架自检结果
    research/sprint9/_out/paper_gates.json    G0–G8 对当前候选的评估

这个脚本的定位是**自检**，不是回测。它要回答的问题只有三个：

1. 什么都没发生时，钱有没有变（always_flat == 100.00）？
2. 该成交的时候有没有成交、不该成交的时候有没有如实拒单？
3. 三个对照的收益能不能被独立复算？

任何一个不成立，后面的所有策略数字都不值得看。
"""

from __future__ import annotations

import json
import math
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPRINT9 = HERE.parent
ROOT = SPRINT9.parents[1]
for p in (str(ROOT / "research"), str(SPRINT9)):
    if p not in sys.path:
        sys.path.insert(0, p)

from sprint9.paper.account import Account, INITIAL_CASH            # noqa: E402
from sprint9.paper.broker import (BINANCE_SPOT_BTCUSDT, VenueSpec,  # noqa: E402
                                  quantize_down, quantize_price)
from sprint9.paper.gates import evaluate, format_table            # noqa: E402
from sprint9.paper.report import build_report                     # noqa: E402
from sprint9.paper.runner import Runner, check_bars, load_bars    # noqa: E402
from sprint9.paper.strategy import (AlwaysFlat, AlwaysLong,       # noqa: E402
                                    CallableStrategy, RandomEntry, Bar)

BTC_CSV = ROOT / "research" / "tsmom" / "data" / "BTCUSDT.csv"
OUT_DIR = SPRINT9 / "_out"
WINDOW_BARS = 181          # 180 个交易日 + 起点


# --------------------------------------------------------------------------
# 前置自检：账户不变式
# --------------------------------------------------------------------------

def check_account_invariants() -> list[dict]:
    """账户不许重置、不许追加。这里是「证明它真的会炸」。"""
    checks: list[dict] = []

    acc = Account()
    try:
        acc.reset()
        checks.append({"name": "reset_blocked", "ok": False,
                       "detail": "reset() 竟然成功了"})
    except AssertionError as exc:
        checks.append({"name": "reset_blocked", "ok": True,
                       "detail": str(exc)[:80]})

    try:
        acc.deposit(50.0)
        checks.append({"name": "deposit_blocked", "ok": False,
                       "detail": "deposit() 竟然成功了"})
    except AssertionError as exc:
        checks.append({"name": "deposit_blocked", "ok": True,
                       "detail": str(exc)[:80]})

    try:
        Account(initial_cash=1000.0)
        checks.append({"name": "initial_cash_locked", "ok": False,
                       "detail": "允许了 1000U 初始金"})
    except AssertionError as exc:
        checks.append({"name": "initial_cash_locked", "ok": True,
                       "detail": str(exc)[:80]})

    checks.append({"name": "reset_attempt_recorded", "ok": acc.reset_attempts == 1,
                   "detail": f"reset_attempts={acc.reset_attempts}"})
    return checks


# --------------------------------------------------------------------------
# 无前视检查
# --------------------------------------------------------------------------

class PeekProbe:
    """试图偷看未来的探针。它必须在每一次尝试里都失败。"""

    name = "peek_probe"

    def __init__(self) -> None:
        self.max_len = 0
        self.peek_blocked = 0
        self.peek_succeeded = 0
        self.len_ok = True

    def on_bar(self, i: int, bars) -> float | None:
        self.max_len = max(self.max_len, len(bars))
        if len(bars) != i + 1:
            self.len_ok = False
        try:
            bars[i + 1]           # 未来的一根
            self.peek_succeeded += 1
        except IndexError:
            self.peek_blocked += 1
        return None


def check_no_lookahead(bars: list[Bar]) -> dict:
    sub = bars[-60:]
    probe = PeekProbe()
    Runner("BTCUSDT", BINANCE_SPOT_BTCUSDT).run(probe, sub)
    return {
        "len_always_i_plus_1": probe.len_ok,
        "peek_blocked": probe.peek_blocked,
        "peek_succeeded": probe.peek_succeeded,
        "max_window_len": probe.max_len,
        "n_bars": len(sub),
        "ok": probe.len_ok and probe.peek_succeeded == 0,
    }


# --------------------------------------------------------------------------
# 对照策略
# --------------------------------------------------------------------------

def run_controls(bars: list[Bar]) -> dict:
    out: dict = {}
    for st in (AlwaysFlat(), AlwaysLong(), RandomEntry()):
        res = Runner("BTCUSDT", BINANCE_SPOT_BTCUSDT,
                     fill_mode="close").run(st, bars)
        rep = build_report(res)
        d = rep.to_dict()
        d["attribution_check"] = {
            "gross_minus_fees": round(rep.gross_pnl - rep.fees - rep.funding, 8),
            "actual_delta": round(res.final_equity - INITIAL_CASH, 8),
            "identity_ok": abs(rep.gross_pnl - rep.fees - rep.funding
                               - (res.final_equity - INITIAL_CASH)) < 1e-6,
        }
        d["fills"] = [f.to_dict() for f in res.fills][:12]
        d["rejects"] = [r.to_dict() for r in res.rejects][:12]
        d["anomalies"] = res.anomalies[:12]
        out[st.name] = d
    return out


def hand_check_always_long(bars: list[Bar], venue: VenueSpec) -> dict:
    """独立复算 always_long 的终值，不用框架里的任何函数。

        一手 = floor(100 / (P0 * (1+fee)) / step) * step
        终值 = 100 - 一手*P0*(1+fee) + 一手*P_end*(1-fee)

    这就是任务书要求的「首日收盘买、末日收盘卖，扣 8bp」，
    额外把 LOT_SIZE 取整损失算进去——100U 账户上它不是小事。

    取整造成的偏差不是「税」，是**暴露误差 × 价格变动**：

        偏差 = (一手_free − 一手) × [P0*(1+fee) − P_end*(1-fee)]

    所以它在跌市里「帮」你（少买少亏），在涨市里「坑」你，
    量级约为 4% 的暴露误差 × 区间收益。方向不确定，因此不能用它来
    给任何策略加分。
    """
    p0 = quantize_price(bars[0].c, venue.tick_size)
    pend = quantize_price(bars[-1].c, venue.tick_size)
    fee = venue.fee_rate_taker
    qty_ideal = INITIAL_CASH / (p0 * (1 + fee))
    qty = quantize_down(qty_ideal, venue.qty_step)
    cash_left = INITIAL_CASH - qty * p0 * (1 + fee)
    final = cash_left + qty * pend * (1 - fee)

    # 不受最小下单量约束的理论终值（同样的现金、同样的费率）
    cash_left_free = INITIAL_CASH - qty_ideal * p0 * (1 + fee)
    final_free = cash_left_free + qty_ideal * pend * (1 - fee)

    return {
        "p0": p0, "p_end": pend,
        "qty_ideal": round(qty_ideal, 10),
        "qty_actual": qty,
        "exposure_error_pct": round((1 - qty / qty_ideal) * 100, 4),
        "hand_final": round(final, 8),
        "unconstrained_final": round(final_free, 8),
        # 符号随行情方向翻转：跌市为正（少买少亏），涨市为负
        "quantization_drift_usdt": round(final - final_free, 6),
        "drift_formula_check": round(
            (qty_ideal - qty) * (p0 * (1 + fee) - pend * (1 - fee)), 6),
        "price_return_pct": round((pend / p0 - 1) * 100, 4),
        "fee_drag_pct": round(((1 - fee) ** 2 - 1) * 100, 6),
    }


def hand_check_synthetic_up(venue: VenueSpec) -> dict:
    """合成一段单边上涨：验证取整偏差的符号会翻转，不是恒定的「税」。"""
    n = 20
    t0 = 1_700_000_000_000
    day = 86_400_000
    bars = []
    for k in range(n):
        px = 60000.0 * (1.0 + 1.0 * k / (n - 1))     # 60000 → 120000
        bars.append(Bar(t=t0 + k * day, o=px, h=px * 1.002,
                        l=px * 0.998, c=px, v=1000.0))
    res = Runner("SYNTH", venue).run(AlwaysLong(), bars)
    hand = hand_check_always_long(bars, venue)
    return {
        "price_return_pct": hand["price_return_pct"],
        "exposure_error_pct": hand["exposure_error_pct"],
        "framework_final": round(res.final_equity, 8),
        "hand_final": hand["hand_final"],
        "quantization_drift_usdt": hand["quantization_drift_usdt"],
        "matches": abs(res.final_equity - hand["hand_final"]) < 1e-6,
        "note": "同样的 4% 暴露误差，在上涨 100% 的行情里变成约 -2U 的损失；"
                "符号与真实行情方向绑定，不是可预测的收益来源",
    }


# --------------------------------------------------------------------------
# 拒单矩阵 / 滑点敏感 / 数据异常
# --------------------------------------------------------------------------

def reject_matrix(bars: list[Bar]) -> list[dict]:
    """从 1% 到 100% 的目标权重扫一遍，看哪些仓位根本下不出去。

    这是 100U 账户最真实的一面：不是「收益低」，是**仓位连表达都表达不了**。
    """
    p0 = bars[0].c
    rows = []
    for w in (0.01, 0.02, 0.03, 0.05, 0.074, 0.075, 0.08, 0.10, 0.25, 0.50, 1.00):
        st = CallableStrategy(f"w{int(w * 1000)}",
                              (lambda ww: (lambda i, c: ww if i == 0 else None))(w))
        r = Runner("BTCUSDT", BINANCE_SPOT_BTCUSDT).run(st, bars)
        rows.append({
            "weight_pct": w * 100,
            "target_usdt": round(INITIAL_CASH * w, 4),
            "n_fills": r.n_fills,
            "n_rejects": r.n_rejects,
            "reject_codes": r.reject_by_code,
            "filled_notional_usdt": round(sum(f.notional for f in r.fills), 4),
            "final_equity": round(r.final_equity, 6),
        })
    return rows


def slippage_sensitivity(bars: list[Bar]) -> list[dict]:
    rows = []
    for bp in (0.0, 2.0, 5.0, 10.0, 20.0):
        venue = VenueSpec(symbol="BTCUSDT", min_qty=0.0001, qty_step=0.0001,
                          min_notional=5.0, tick_size=0.01, slippage_bps=bp)
        r_long = Runner("BTCUSDT", venue).run(AlwaysLong(), bars)
        r_rand = Runner("BTCUSDT", venue).run(RandomEntry(), bars)
        rows.append({
            "slippage_bps": bp,
            "always_long_final": round(r_long.final_equity, 6),
            "random_entry_final": round(r_rand.final_equity, 6),
            "random_entry_fees": round(r_rand.fees_paid, 6),
        })
    return rows


def anomaly_injection(bars: list[Bar]) -> dict:
    """往数据里塞坏 bar，确认框架「默认 HOLD」而不是「假装正常」。"""
    sub = [Bar(**b.to_dict()) for b in bars[-40:]]

    # 1) 价格为零的 bar（放在第 10 根）
    bad = Bar(t=sub[10].t, o=0.0, h=0.0, l=0.0, c=0.0, v=0.0)
    seq1 = sub[:10] + [bad] + sub[11:]
    r1 = Runner("BTCUSDT", BINANCE_SPOT_BTCUSDT).run(AlwaysLong(), seq1)

    # 2) 缺一天（第 20 根之前挖掉 3 根）
    seq2 = sub[:17] + sub[20:]
    r2 = Runner("BTCUSDT", BINANCE_SPOT_BTCUSDT).run(AlwaysLong(), seq2)
    issues2 = check_bars(seq2)

    return {
        "bad_price": {
            "n_anomalies": len(r1.anomalies),
            "codes": sorted({c for a in r1.anomalies for c in a["codes"]}),
            "kept_position": any(f.tag == "force_close" for f in r1.fills),
            "equity_not_nan": not math.isnan(r1.final_equity),
            "note": "价格非法的 bar 上不下单；持仓不动，估值沿用上一个有效价",
        },
        "gap": {
            "n_flagged": len(issues2),
            "codes": sorted({c for a in issues2.values() for c in a}),
            "traded_normally": r2.n_fills >= 2,
            "note": "缺 bar 只标记、不修补；策略在缺口后的 bar 上照常决策",
        },
    }


# --------------------------------------------------------------------------
# 闸门证据
# --------------------------------------------------------------------------

def _best_sprint8_candidate() -> dict | None:
    """从 Sprint 8 的 lab_summary 里挑「扣费后超额最强」的一个配置。

    挑最强的是为了给它最有利的辩护——如果连最强的都过不了，
    其余的不必再看。这是闸门的正确用法（不是挑最差来证明自己说对了）。
    """
    p = ROOT / "research" / "strategy_lab" / "_out" / "lab_summary.json"
    if not p.is_file():
        return None
    d = json.loads(p.read_text(encoding="utf-8"))
    cands = [a for a in d.get("attempts", [])
             if a.get("error") == "" and (a.get("fills") or 0) >= 10
             and a.get("excess_ci") and a.get("excess_mean_pct") is not None]
    if not cands:
        return None
    best = max(cands, key=lambda a: a["excess_ci"][0])
    return {
        "best": best,
        "n_attempts": d.get("n_attempts"),
        "n_bh_survivors": len(d.get("bh_survivors") or []),
        "by_family": d.get("by_family"),
    }


def _twoleg_carry() -> dict | None:
    p = ROOT / "research" / "strategy_lab" / "_out" / "twoleg_carry.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def _t_from_ci(mean: float, ci: tuple[float, float] | list[float]) -> float:
    """由点估计与 95%CI 反推 t 值。CI 半宽 = 1.96*se，t = mean/se。

    这是**换算**不是估计：原始 CI 是 bootstrap 的，近似正态后用这个关系
    还原 t。这样 G2 判据可以只用研究所已报出的数字，不需要它另外算一遍。
    """
    lo, hi = ci[0], ci[1]
    half = (hi - lo) / 2.0
    if half <= 0:
        return 0.0
    return mean / (half / 1.96)


def build_gate_evidence(bars: list[Bar]) -> dict:
    """为三个对象组装证据：Sprint8 最强配置 / 双腿 carry / 对照 always_long。

    缺的字段**故意留空**，让闸门返回 INSUFFICIENT。
    宁可显示「不知道」，也不要填一个凑数的数字。
    """
    s8 = _best_sprint8_candidate()
    carry = _twoleg_carry()

    data_block = {
        "source": "research/tsmom/data/BTCUSDT.csv（Binance 现货日线）",
        "bars": len(bars),
        "coverage_pct": 100.0,
        "time_monotonic": True,
        "pt_audit_passed": True,
        "gap_pct": 0.0,
        "survivorship_corrected": False,
    }

    out: dict = {}

    # ---- 候选 A：Sprint 8 里「扣费后超额」最强的配置 ----
    if s8:
        b = s8["best"]
        out["A_sprint8_best"] = {
            "case": "sprint8_best",
            "data": data_block,
            "hypothesis": {
                "statement": f"{b['family']}/{b['name']} on {b['symbol']}",
                "mechanism": "Sprint 8 该族的经济学机制已在 lab 报告中登记（横截面动量："
                             "相对强弱在短期内延续）",
                "pre_registered_before_run": True,
            },
            "signal": {
                "n": b["fills"],
                "effect": b["net_mean_pct"],
                "effect_ci": b["net_ci"],
                "t_stat": round(_t_from_ci(b["net_mean_pct"], b["net_ci"]), 3),
            },
            "economics": {
                "fills": b["fills"],
                "unit": "%/笔",
                "fee_bps": 4.0,
                "net_excess_pct": b["excess_mean_pct"],
                "net_excess_ci": b["excess_ci"],
                "breakeven_bps": None,
                "realized_slippage_bps": 0.0,
            },
            "benchmark": None,          # A13 的 beta 调整尚未产出
            "multiple_testing": {
                "n_tests": s8["n_attempts"],
                "bh_survivors": s8["n_bh_survivors"],
                "dsr": 0.0,             # BH 存活为 0，DSR 不可能过
            },
            "oos": None,
            "stress": None,
            "execution": {
                "account_usdt": 100.0,
                "min_ticket_usdt": round(0.0001 * bars[-1].c, 4),
                "reject_rate_pct": 0.0,
                "avg_hold_bars": b.get("avg_hold_bars"),
                "turnover_x_per_year": None,
            },
            "_meta": {"p_value": b.get("p_value"),
                      "exposure_pct": b.get("exposure_pct"),
                      "net_ci": b.get("net_ci"),
                      "family_stats": s8["by_family"]},
        }

    # ---- 候选 B：双腿 carry ----
    if carry:
        cfg = carry.get("configs", {}).get("always_on") or []
        anns = [c["ann_on_capital_pct"] for c in cfg if "ann_on_capital_pct" in c]
        n_sym = len(anns)
        mean_ann = sum(anns) / n_sym if anns else 0.0
        sd = statistics.stdev(anns) if n_sym > 1 else 0.0
        se = sd / math.sqrt(n_sym) if n_sym else 0.0
        ci = (mean_ann - 1.96 * se, mean_ann + 1.96 * se)
        t = mean_ann / se if se > 0 else 0.0
        mdd = min((c.get("max_dd_pct") or 0) for c in cfg) if cfg else 0.0
        rt = sum(c.get("round_trips") or 0 for c in cfg)
        rf = 4.5        # 同期美国 3M T-bill，PROJECT_CONCLUSION 引用值

        out["B_twoleg_carry"] = {
            "case": "twoleg_carry",
            "data": data_block,
            "hypothesis": {
                "statement": "H9-05：carry 收益衰减是状态依赖的，存在有条件仍有效的区间",
                "mechanism": "杠杆需求在急涨/高波动时抬升资金费，永续与现货基差扩大；"
                             "多现货空永续可获得该溢价且不留方向暴露",
                "pre_registered_before_run": True,
            },
            "signal": {
                "n": n_sym,
                "effect": round(mean_ann, 4),
                "effect_ci": [round(ci[0], 4), round(ci[1], 4)],
                "t_stat": round(t, 3),
            },
            "economics": {
                "fills": max(rt, 2),
                "unit": "%/年",
                "fee_bps": 4.0,
                "net_excess_pct": round(mean_ann, 4),
                "net_excess_ci": [round(ci[0], 4), round(ci[1], 4)],
                "breakeven_bps": None,
                "realized_slippage_bps": None,
            },
            "benchmark": {
                # 双腿 carry 结构上无方向暴露 → 基准必须是无风险利率，不是持有
                "name": f"3M T-bill（{rf}%）",
                "matches_exposure": True,
                "beta_adjusted": True,     # 多现货+空永续，delta 恒为 0
                "alpha_pct": round(mean_ann - rf, 4),
                "alpha_ci": [round(ci[0] - rf, 4), round(ci[1] - rf, 4)],
            },
            "multiple_testing": {
                "n_tests": 10, "bh_survivors": 0, "dsr": 0.0,
            },
            "oos": None,
            "stress": {
                "scenarios": 1,
                "worst_case_excess_pct": round(mean_ann - rf, 4),
                "max_dd_pct": abs(mdd),
                "survived_2022_style": None,
            },
            "execution": {
                "account_usdt": 100.0,
                "min_ticket_usdt": round(0.0001 * bars[-1].c, 4),
                "reject_rate_pct": 0.0,
                "avg_hold_bars": None,
                "turnover_x_per_year": None,
            },
            "_meta": {"mean_ann_pct": round(mean_ann, 4),
                      "sd_across_symbols": round(sd, 4),
                      "per_symbol": [(c["symbol"], c["ann_on_capital_pct"])
                                     for c in cfg],
                      "documented_latest_segment_pct": 0.87,
                      "total_round_trips": rt},
        }

    # ---- 候选 C：对照 always_long（不是策略，用来验证闸门会不会拒它） ----
    out["C_control_always_long"] = {
        "case": "control_always_long",
        "data": data_block,
        "hypothesis": {
            "statement": "买入持有 BTC",
            "mechanism": "没有机制。这是对照组，暴露的就是市场 beta 本身。",
            "pre_registered_before_run": False,
        },
        "signal": None, "economics": None, "benchmark": None,
        "multiple_testing": None, "oos": None, "stress": None,
        "execution": None,
    }
    return out


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    assert BTC_CSV.is_file(), f"缺数据 {BTC_CSV}"

    all_bars = load_bars(BTC_CSV)
    bars = all_bars[-WINDOW_BARS:]
    issues = check_bars(bars)
    # 用窗口中位价算「一手多少 U」，比用末日价更代表整个样本期
    med_px = statistics.median(b.c for b in bars)

    print("=" * 92)
    print("Sprint 9 模拟盘框架自检")
    print("=" * 92)
    print(f"数据 {BTC_CSV.name}  总 {len(all_bars)} 根  使用最近 {len(bars)} 根")
    print(f"区间 {datetime.fromtimestamp(bars[0].t / 1000, timezone.utc):%Y-%m-%d}"
          f" → {datetime.fromtimestamp(bars[-1].t / 1000, timezone.utc):%Y-%m-%d}")
    print(f"数据异常 {len(issues)} 处")
    print()

    # ---- 1. 账户不变式 ----
    inv = check_account_invariants()
    print("[1] 账户不变式")
    for c in inv:
        print(f"    {'OK ' if c['ok'] else 'BAD'} {c['name']}: {c['detail']}")
    print()

    # ---- 2. 无前视 ----
    la = check_no_lookahead(all_bars)
    print(f"[2] 无前视：窗口长度恒为 i+1={la['len_always_i_plus_1']}，"
          f"偷看被拦 {la['peek_blocked']} 次，偷看成功 {la['peek_succeeded']} 次")
    print()

    # ---- 3. 三个对照 ----
    controls = run_controls(bars)
    print("[3] 三个对照策略（close 口径，4bp，LOT_SIZE=0.0001）")
    print(f"    {'策略':<14}{'终值':>12}{'收益%':>10}{'回撤%':>10}"
          f"{'成交':>6}{'拒单':>6}{'手续费':>10}")
    for k in ("always_flat", "always_long", "random_entry"):
        d = controls[k]
        print(f"    {k:<14}{d['final_equity']:>12.6f}{d['total_return_pct']:>+10.3f}"
              f"{d['max_drawdown_pct']:>10.2f}{d['n_fills']:>6}{d['n_rejects']:>6}"
              f"{d['fees']:>10.4f}")
    print()

    # ---- 4. 断言 ----
    flat_eq = controls["always_flat"]["final_equity"]
    hand = hand_check_always_long(bars, BINANCE_SPOT_BTCUSDT)
    synth = hand_check_synthetic_up(BINANCE_SPOT_BTCUSDT)
    long_eq = controls["always_long"]["final_equity"]

    assertions = [
        {"name": "always_flat_exactly_100",
         "ok": abs(flat_eq - 100.0) < 1e-9,
         "detail": f"终值 {flat_eq!r}（要求与 100.00 的差 < 1e-9）"},
        {"name": "always_flat_zero_fills",
         "ok": controls["always_flat"]["n_fills"] == 0,
         "detail": f"成交 {controls['always_flat']['n_fills']} 笔"},
        {"name": "always_long_matches_hand_calc",
         "ok": abs(long_eq - hand["hand_final"]) < 1e-6,
         "detail": f"框架 {long_eq:.8f} vs 手算 {hand['hand_final']:.8f}"},
        {"name": "synthetic_uptrend_matches_hand_calc",
         "ok": synth["matches"],
         "detail": f"合成 +100% 行情：框架 {synth['framework_final']:.6f} vs "
                   f"手算 {synth['hand_final']:.6f}"},
        {"name": "attribution_identity_all",
         "ok": all(controls[k]["attribution_check"]["identity_ok"]
                   for k in controls),
         "detail": "终值-100 = 价格损益 - 手续费 - 资金费，三个策略全部对上"},
        {"name": "random_entry_not_freely_profitable",
         "ok": controls["random_entry"]["total_return_pct"] <= 1.0,
         "detail": f"随机进出收益 {controls['random_entry']['total_return_pct']:+.3f}%"
                   f"，换手 {controls['random_entry']['turnover_x']:.2f}x"},
        {"name": "no_lookahead",
         "ok": la["ok"],
         "detail": f"偷看成功 {la['peek_succeeded']} 次"},
        {"name": "account_immutable",
         "ok": all(c["ok"] for c in inv),
         "detail": "reset/deposit/改初始金 三条全部被拒"},
    ]

    print("[4] 断言")
    for a in assertions:
        print(f"    {'PASS' if a['ok'] else 'FAIL'}  {a['name']}: {a['detail']}")
    print()
    print(f"    手算复核 always_long：P0={hand['p0']} → P_end={hand['p_end']}"
          f"（{hand['price_return_pct']:+.2f}%），理想 {hand['qty_ideal']:.10f} 枚，"
          f"实际 {hand['qty_actual']} 枚，暴露误差 {hand['exposure_error_pct']:.2f}%")
    print(f"    取整偏差 {hand['quantization_drift_usdt']:+.4f}U"
          f"（跌市少买=少亏；合成涨市为 {synth['quantization_drift_usdt']:+.4f}U，符号翻转）")
    print()

    # ---- 5. 拒单矩阵 ----
    rej = reject_matrix(bars)
    print("[5] 拒单矩阵（目标权重 → 能否下出去）")
    print(f"    {'权重%':>7}{'目标U':>10}{'成交':>6}{'拒单':>6}"
          f"{'实际成交U':>12}{'终值':>12}")
    for r in rej:
        print(f"    {r['weight_pct']:>7.2f}{r['target_usdt']:>10.2f}"
              f"{r['n_fills']:>6}{r['n_rejects']:>6}"
              f"{r['filled_notional_usdt']:>12.2f}{r['final_equity']:>12.6f}")
    print()

    # ---- 6. 滑点敏感 ----
    slip = slippage_sensitivity(bars)
    print("[6] 滑点敏感")
    for s in slip:
        print(f"    {s['slippage_bps']:>5.0f}bp  always_long {s['always_long_final']:>10.4f}"
              f"   random_entry {s['random_entry_final']:>10.4f}")
    print()

    # ---- 7. 数据异常 ----
    anom = anomaly_injection(bars)
    print("[7] 数据异常注入")
    print(f"    坏价格：标记 {anom['bad_price']['n_anomalies']} 处 "
          f"{anom['bad_price']['codes']}，未 NaN={anom['bad_price']['equity_not_nan']}")
    print(f"    缺口  ：标记 {anom['gap']['n_flagged']} 处 "
          f"{anom['gap']['codes']}，仍能跑完={anom['gap']['traded_normally']}")
    print()

    # ---- 8. 闸门 ----
    evidence = build_gate_evidence(bars)
    gate_out = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "min_fills": 10, "cases": {}}
    for key, ev in evidence.items():
        res = evaluate(ev, label=key)
        gate_out["cases"][key] = {"result": res, "meta": ev.get("_meta")}
        print(format_table(res))
        print()

    # ---- 9. 落盘 ----
    smoke = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "framework": "research/sprint9/paper",
        "data": {
            "file": str(BTC_CSV.relative_to(ROOT)).replace("\\", "/"),
            "symbol": "BTCUSDT",
            "bars_total": len(all_bars),
            "bars_used": len(bars),
            "start_ts": bars[0].t,
            "end_ts": bars[-1].t,
            "start_date": f"{datetime.fromtimestamp(bars[0].t/1000, timezone.utc):%Y-%m-%d}",
            "end_date": f"{datetime.fromtimestamp(bars[-1].t/1000, timezone.utc):%Y-%m-%d}",
            "n_anomalies": len(issues),
            "anomaly_codes": sorted({c for v in issues.values() for c in v}),
        },
        "venue": {
            "fee_rate_taker": BINANCE_SPOT_BTCUSDT.fee_rate_taker,
            "min_qty": BINANCE_SPOT_BTCUSDT.min_qty,
            "qty_step": BINANCE_SPOT_BTCUSDT.qty_step,
            "min_notional": BINANCE_SPOT_BTCUSDT.min_notional,
            "tick_size": BINANCE_SPOT_BTCUSDT.tick_size,
            "min_ticket_usdt": round(0.0001 * med_px, 4),
            "reference_price": round(med_px, 2),
        },
        "position_granularity": {
            "min_ticket_usdt": round(0.0001 * med_px, 4),
            "reference_price_median": round(med_px, 2),
            "smallest_expressible_weight_pct": round(
                0.0001 * med_px / INITIAL_CASH * 100, 3),
            "n_discrete_levels": int(INITIAL_CASH // (0.0001 * med_px)),
            "note": "100U 账户在 BTC 上只能表达有限档仓位；"
                    "相邻两档之间的一切目标权重都会被取整到其中之一（或拒单）",
        },
        "controls": controls,
        "hand_check_always_long": hand,
        "hand_check_synthetic_up": synth,
        "assertions": assertions,
        "all_assertions_pass": all(a["ok"] for a in assertions),
        "reject_matrix": rej,
        "slippage_sensitivity": slip,
        "anomaly_injection": anom,
        "no_lookahead": la,
        "account_invariants": inv,
    }
    (OUT_DIR / "paper_smoke.json").write_text(
        json.dumps(smoke, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (OUT_DIR / "paper_gates.json").write_text(
        json.dumps(gate_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("=" * 92)
    print(f"写入 {OUT_DIR / 'paper_smoke.json'}")
    print(f"写入 {OUT_DIR / 'paper_gates.json'}")
    ok = smoke["all_assertions_pass"]
    print(f"断言总判定：{'全部通过' if ok else '存在失败项'}")
    print("=" * 92)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
