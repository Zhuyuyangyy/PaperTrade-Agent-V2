"""G0–G8 上线闸门。

## 这个模块解决的具体问题

Sprint 8 的教训是：**一个策略只要有一层好看，就会被当成「差不多了」。**
breakout 净均值 +7.05%、xsection 有 14 个配置净 CI 下界 > 0、volrange
净均值 +3.19%——三层都「看起来能赚」，但扣掉同期限持有之后全部归零。

所以闸门的核心不是「打几分」，而是**顺序 + 不可跳级**：

    G0 → G1 → G2 → G3 → G4 → G5 → G6 → G7 → G8

任何一层返回 `FAIL` / `BLOCKED` / `INSUFFICIENT`，后面全部 `SKIPPED`，
理由写明「上游 Gx 未通过」。

**为什么 INSUFFICIENT 也阻断**：缺证据和证据为负，在「能不能上线」这个
问题上是同一个答案——不能。如果允许「缺证据」继续往下走，最后就会看到
「G8 通过（100U 能下单）」，然后有人拿这句话去要资金。这正是要防的。

## 四种状态 + 一种跳过

| 状态 | 含义 | 谁来用 |
|---|---|---|
| `PASS`        | 该层证据满足预设判据 | 检查器 |
| `FAIL`        | 有证据，且证明不成立 | 检查器 |
| `INSUFFICIENT`| 证据不足/字段缺失，无法判断 | 检查器 |
| `BLOCKED`     | 结构性不可测（如无队列数据、无交割合约历史） | 检查器 |
| `SKIPPED`     | 上游未通过，本层不评估 | 检查器（自动） |

`BLOCKED` 与 `INSUFFICIENT` 的区别值得写清楚：前者是「这台机器上永远
做不出来」，后者是「再做点工作就能判断」。混用会让失败原因失真。

## 证据格式

`evaluate(evidence)` 接受一个嵌套字典，字段缺失一律 `INSUFFICIENT`。
完整字段见 `EVIDENCE_SCHEMA`。这样做的代价是写起来啰嗦，好处是
**每个 PASS 都对应一个具体的数字**，而不是一段形容词。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

PASS = "PASS"
FAIL = "FAIL"
INSUFFICIENT = "INSUFFICIENT"
BLOCKED = "BLOCKED"
SKIPPED = "SKIPPED"

# 阻断下游的状态。INSUFFICIENT 也在内，理由见模块 docstring。
BLOCKING = {FAIL, BLOCKED, INSUFFICIENT}

# 判据常量（预注册，跑之前定好，不按结果回调）
MIN_FILLS = 10              # 与 spec.falsify_if 一致
MIN_IC_T = 2.0
MDD_LIMIT_PCT = 25.0        # 100U 账户能承受的最大回撤
MIN_TICKET_SHARE_PCT = 15.0  # 单笔最小下单占账户比例上限
MAX_REJECT_RATE_PCT = 20.0


@dataclass
class GateResult:
    gate: str
    name: str
    status: str
    reason: str
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"gate": self.gate, "name": self.name, "status": self.status,
                "reason": self.reason, "evidence": self.evidence}


GATE_NAMES = {
    "G0": "数据可信与时间一致性",
    "G1": "存在明确经济学假设",
    "G2": "信号有可测量预测价值",
    "G3": "扣除现实成本后正向经济价值",
    "G4": "相对适当基准仍有超额",
    "G5": "多重检验及统计稳健性",
    "G6": "独立样本外/前瞻验证",
    "G7": "压力测试下风险可接受",
    "G8": "100U 账户实际执行可行",
}

EVIDENCE_SCHEMA = {
    "data": ["source", "bars", "coverage_pct", "time_monotonic",
             "pt_audit_passed", "survivorship_corrected", "gap_pct"],
    "hypothesis": ["statement", "mechanism", "pre_registered_before_run"],
    # 信号层二选一：(ic, ic_ci) 或 (effect, effect_ci)，后者用于「逐笔/逐年效应」
    "signal": ["n", "t_stat", "ic|effect", "ic_ci|effect_ci"],
    "economics": ["fills", "unit", "fee_bps", "net_excess_pct",
                  "net_excess_ci", "breakeven_bps", "realized_slippage_bps"],
    "benchmark": ["name", "matches_exposure", "beta_adjusted", "alpha_pct",
                  "alpha_ci"],
    "multiple_testing": ["n_tests", "bh_survivors", "dsr"],
    "oos": ["period", "oos_fills", "oos_excess_pct", "tuned_on_oos"],
    "stress": ["scenarios", "worst_case_excess_pct", "max_dd_pct",
               "survived_2022_style"],
    "execution": ["account_usdt", "min_ticket_usdt", "reject_rate_pct",
                  "avg_hold_bars", "turnover_x_per_year"],
}


def _get(ev: dict, path: str):
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _missing(ev: dict, paths: list[str]) -> list[str]:
    return [p for p in paths if _get(ev, p) is None]


# --------------------------------------------------------------------------
# 各层判据
# --------------------------------------------------------------------------

def gate_g0(ev: dict) -> tuple[str, str]:
    need = ["data.source", "data.bars", "data.time_monotonic",
            "data.pt_audit_passed"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    if not _get(ev, "data.time_monotonic"):
        return FAIL, "时间戳非单调，bar 顺序不可信"

    if not _get(ev, "data.pt_audit_passed"):
        return FAIL, "PIT（point-in-time）审计未通过，存在前视或时区错位风险"

    gap = _get(ev, "data.gap_pct")
    if gap is not None and gap > 1.0:
        return FAIL, f"数据缺口率 {gap:.2f}% > 1%，覆盖不足"

    if _get(ev, "data.survivorship_corrected") is False:
        # 只影响横截面结论，不直接否决时序策略，但要标注
        return PASS, "数据可信，但未含退市标的（横截面结论不可用，时序可用）"

    return PASS, (f"数据源 {_get(ev, 'data.source')}，{_get(ev, 'data.bars')} 根，"
                  f"时间单调、PIT 通过")


def gate_g1(ev: dict) -> tuple[str, str]:
    need = ["hypothesis.statement", "hypothesis.mechanism",
            "hypothesis.pre_registered_before_run"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    mech = str(_get(ev, "hypothesis.mechanism") or "").strip()
    if len(mech) < 20:
        return FAIL, "机制描述过于笼统（<20 字），无法区分「有假说」与「有说法」"

    if _get(ev, "hypothesis.pre_registered_before_run") is not True:
        return FAIL, "假说未在跑数据之前登记，属于事后叙事，不可采信"

    return PASS, "假说与机制已在跑数前登记"


def gate_g2(ev: dict) -> tuple[str, str]:
    """信号层预测力。

    接受两种等价表达：

    * `signal.ic` + `signal.ic_ci`       —— 横截面/时序相关系数
    * `signal.effect` + `signal.effect_ci` —— 逐笔或逐年的效应量

    后者是给「逐笔收益」口径的研究用的（Sprint 8 全部是这种）。
    两种都要求 **CI 下界与点估计同号**，即「预测方向可辨识」，
    而不是「点估计看着是正的」。
    """
    need = ["signal.n", "signal.t_stat"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    has_ic = _get(ev, "signal.ic") is not None and _get(ev, "signal.ic_ci") is not None
    has_eff = (_get(ev, "signal.effect") is not None
               and _get(ev, "signal.effect_ci") is not None)
    if not (has_ic or has_eff):
        return INSUFFICIENT, "缺字段 signal.ic/ic_ci 或 signal.effect/effect_ci"

    n = _get(ev, "signal.n")
    if n < MIN_FILLS:
        return FAIL, f"样本 {n} < 预注册门槛 {MIN_FILLS}，无法判断预测力"

    key, cikey = ("ic", "ic_ci") if has_ic else ("effect", "effect_ci")
    val = _get(ev, f"signal.{key}")
    lo, hi = _get(ev, f"signal.{cikey}")[0], _get(ev, f"signal.{cikey}")[1]
    t = _get(ev, "signal.t_stat")

    if abs(val) < 1e-9:
        return FAIL, f"{key} 约为 0，信号与未来收益无关"
    if lo <= 0 <= hi:
        return FAIL, f"{key}={val:+.4f}，95%CI [{lo:+.4f}, {hi:+.4f}] 跨零，预测力不可辨识"
    if abs(t) < MIN_IC_T:
        return FAIL, f"t={t:.2f} < {MIN_IC_T}，预测力不足"

    return PASS, (f"{key}={val:+.4f}（CI [{lo:+.4f}, {hi:+.4f}]，"
                  f"t={t:.2f}，n={n}）")


def gate_g3(ev: dict) -> tuple[str, str]:
    need = ["economics.fills", "economics.net_excess_pct",
            "economics.net_excess_ci", "economics.fee_bps"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    fills = _get(ev, "economics.fills")
    if fills < MIN_FILLS:
        return FAIL, f"成交 {fills} 笔 < {MIN_FILLS}，成本估计不可靠"

    unit = _get(ev, "economics.unit") or "%"
    mean = _get(ev, "economics.net_excess_pct")
    lo = _get(ev, "economics.net_excess_ci")[0]
    if mean <= 0:
        return FAIL, f"扣费后效应 {mean:+.4f}{unit} <= 0"
    if lo <= 0:
        return FAIL, f"扣费后 CI 下界 {lo:+.4f}{unit} <= 0，正效应不显著"

    be = _get(ev, "economics.breakeven_bps")
    slip = _get(ev, "economics.realized_slippage_bps")
    if be is not None and slip is not None and be <= slip:
        return FAIL, f"盈亏平衡滑点 {be:.2f}bp <= 可实现滑点 {slip:.2f}bp"

    return PASS, (f"扣费后效应 {mean:+.4f}{unit}（CI 下界 {lo:+.4f}{unit}），"
                  f"手续费 {_get(ev, 'economics.fee_bps')}bp，{fills} 笔")


def gate_g4(ev: dict) -> tuple[str, str]:
    need = ["benchmark.name", "benchmark.matches_exposure",
            "benchmark.beta_adjusted", "benchmark.alpha_pct",
            "benchmark.alpha_ci"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    if not _get(ev, "benchmark.matches_exposure"):
        return FAIL, "基准与策略暴露不匹配（有方向暴露应与同期限持有比，无暴露应与无风险利率比）"
    if not _get(ev, "benchmark.beta_adjusted"):
        return FAIL, "未做因子/beta 调整，所谓超额可能只是 beta"

    alpha = _get(ev, "benchmark.alpha_pct")
    lo = _get(ev, "benchmark.alpha_ci")[0]
    if alpha <= 0:
        return FAIL, f"对基准 {_get(ev, 'benchmark.name')} 的超额 {alpha:+.4f}% <= 0"
    if lo <= 0:
        return FAIL, f"超额 CI 下界 {lo:+.4f}% <= 0"

    return PASS, f"相对 {_get(ev, 'benchmark.name')} 超额 {alpha:+.4f}%（下界 {lo:+.4f}%）"


def gate_g5(ev: dict) -> tuple[str, str]:
    need = ["multiple_testing.n_tests", "multiple_testing.bh_survivors",
            "multiple_testing.dsr"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    n = _get(ev, "multiple_testing.n_tests")
    surv = _get(ev, "multiple_testing.bh_survivors")
    dsr = _get(ev, "multiple_testing.dsr")

    if n < 2:
        return FAIL, f"检验数 {n} 过小，无法评估多重检验风险（可能只是没试够）"
    if surv < 1:
        return FAIL, f"{n} 个检验里 BH 存活 {surv} 个"
    if dsr < 0.95:
        return FAIL, f"DSR {dsr:.3f} < 0.95（试错次数已计入分母）"

    return PASS, f"BH 存活 {surv}/{n}，DSR {dsr:.3f}"


def gate_g6(ev: dict) -> tuple[str, str]:
    need = ["oos.period", "oos.oos_fills", "oos.oos_excess_pct",
            "oos.tuned_on_oos"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    if _get(ev, "oos.tuned_on_oos"):
        return FAIL, "样本外区间被用于调参，已丧失独立性"

    n = _get(ev, "oos.oos_fills")
    if n < MIN_FILLS:
        return FAIL, f"样本外仅 {n} 笔 < {MIN_FILLS}，不足以验证"

    ex = _get(ev, "oos.oos_excess_pct")
    if ex <= 0:
        return FAIL, f"样本外超额 {ex:+.4f}% <= 0，样本内结论未复现"

    return PASS, f"样本外（{_get(ev, 'oos.period')}）{n} 笔，超额 {ex:+.4f}%"


def gate_g7(ev: dict) -> tuple[str, str]:
    need = ["stress.scenarios", "stress.worst_case_excess_pct",
            "stress.max_dd_pct"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    if _get(ev, "stress.scenarios") < 3:
        return INSUFFICIENT, f"压力场景 {_get(ev, 'stress.scenarios')} 个 < 3，覆盖不足"

    mdd = _get(ev, "stress.max_dd_pct")
    if mdd > MDD_LIMIT_PCT:
        return FAIL, f"最大回撤 {mdd:.1f}% > 上限 {MDD_LIMIT_PCT}%"

    worst = _get(ev, "stress.worst_case_excess_pct")
    if worst <= 0:
        return FAIL, f"最差场景超额 {worst:+.4f}% <= 0，收益依赖顺利情形"

    if _get(ev, "stress.survived_2022_style") is False:
        return FAIL, "未通过 2022 式单边下跌/流动性枯竭场景"

    return PASS, (f"{_get(ev, 'stress.scenarios')} 个场景，"
                  f"最差超额 {worst:+.4f}%，回撤 {mdd:.1f}%")


def gate_g8(ev: dict) -> tuple[str, str]:
    need = ["execution.account_usdt", "execution.min_ticket_usdt",
            "execution.reject_rate_pct"]
    miss = _missing(ev, need)
    if miss:
        return INSUFFICIENT, f"缺字段 {miss}"

    acct = _get(ev, "execution.account_usdt")
    ticket = _get(ev, "execution.min_ticket_usdt")
    share = ticket / acct * 100.0 if acct else 999.0

    if share > MIN_TICKET_SHARE_PCT:
        return FAIL, (f"最小下单额 {ticket:.2f}U 占账户 {share:.1f}% > "
                      f"{MIN_TICKET_SHARE_PCT}%，仓位粒度太粗，无法做风控")

    rr = _get(ev, "execution.reject_rate_pct")
    if rr > MAX_REJECT_RATE_PCT:
        return FAIL, f"拒单率 {rr:.1f}% > {MAX_REJECT_RATE_PCT}%"

    return PASS, (f"{acct:.0f}U 账户，最小单 {ticket:.2f}U"
                  f"（{share:.1f}%），拒单率 {rr:.1f}%")


GATES: list[tuple[str, Callable[[dict], tuple[str, str]]]] = [
    ("G0", gate_g0), ("G1", gate_g1), ("G2", gate_g2), ("G3", gate_g3),
    ("G4", gate_g4), ("G5", gate_g5), ("G6", gate_g6), ("G7", gate_g7),
    ("G8", gate_g8),
]


# --------------------------------------------------------------------------
# 执行器
# --------------------------------------------------------------------------

def evaluate(evidence: dict, label: str = "",
             gates: list[tuple[str, Callable[[dict], tuple[str, str]]]] | None = None
             ) -> dict:
    """顺序评估，一旦被阻断，后续全部 SKIPPED。

    返回可直接序列化的 dict，含 `verdict`（PASS 或 HOLD）。
    """
    gates = gates or GATES
    results: list[GateResult] = []
    blocker: GateResult | None = None

    for gid, fn in gates:
        name = GATE_NAMES[gid]
        if blocker is not None:
            results.append(GateResult(
                gate=gid, name=name, status=SKIPPED,
                reason=f"上游 {blocker.gate} 为 {blocker.status}，本层不评估"
                       f"（不允许后层成绩掩盖前层失败）"))
            continue
        status, reason = fn(evidence)
        gr = GateResult(gate=gid, name=name, status=status, reason=reason)
        results.append(gr)
        if status in BLOCKING:
            blocker = gr

    first_block = next((r for r in results if r.status in BLOCKING), None)
    return {
        "label": label,
        "verdict": PASS if all(r.status == PASS for r in results) else "HOLD",
        "blocked_at": first_block.gate if first_block else None,
        "blocked_status": first_block.status if first_block else None,
        "blocked_reason": first_block.reason if first_block else None,
        "n_pass": sum(1 for r in results if r.status == PASS),
        "n_skipped": sum(1 for r in results if r.status == SKIPPED),
        "gates": [r.to_dict() for r in results],
    }


def format_table(result: dict) -> str:
    """终端表格，便于人工核对。"""
    lines = [f"闸门评估：{result['label']}", "-" * 78]
    for g in result["gates"]:
        lines.append(f"{g['gate']} {g['name']:<24} {g['status']:<13} {g['reason']}")
    lines.append("-" * 78)
    lines.append(f"结论：{result['verdict']}"
                 + (f"（卡在 {result['blocked_at']} {result['blocked_status']}）"
                    if result["blocked_at"] else ""))
    return "\n".join(lines)
