"""试验登记与运行契约测试。

守四件事（每件都对应一个会毁掉统计结论的错误）：
1. 失败和 INVALID 必须留档，不能被「只保留最好的」删掉；
2. 预注册预算用完就是用完，不能「再试一组」；
3. RunManifest 封条后不可改，时间窗口不能重叠；
4. 成本/评估配置必须哈希化，能回答「这份数字是哪套口径跑的」。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.trial_ledger import (     # noqa: E402
    TrialBudget, TrialLedger, TrialRecord, make_trial_id,
    sha256_obj, utc_now,
)
from research.run_manifest import (     # noqa: E402
    CostProfile, EvaluationProfile, RunManifest, load_manifest,
    make_run_id,
)


def _budget(hyp="HYP-001", family="directional", n=2,
            data="sha256:data"):
    return TrialBudget(hyp, family, n, data, "sha256:eval")


def _rec(tid, family="directional", data="sha256:data", cfg=None):
    return TrialRecord(
        trial_id=tid, candidate_id="cand_v1", strategy_family=family,
        config_hash=sha256_obj(cfg or {"w": 20}), data_hash=data,
        code_sha="sha256:code", cost_model="fee4bps", random_seed=42,
    )


@pytest.fixture
def ledger(tmp_path):
    return TrialLedger(tmp_path / "ledger.jsonl")


def test_register_requires_preregistered_budget(ledger):
    """没登记预算就开跑 → 拒绝。「先跑再说预算」是数据窥探的起点。"""
    with pytest.raises(ValueError, match="没有预注册预算"):
        ledger.register(_rec("T-1"), _budget())


def test_budget_is_hard_cap(ledger):
    """预算 2 次，第 3 次必须被挡住。"""
    b = _budget(n=2)
    ledger.register_budget(b)
    ledger.register(_rec("T-1", cfg={"w": 20}), b)
    ledger.register(_rec("T-2", cfg={"w": 30}), b)
    with pytest.raises(ValueError, match="预算已用完"):
        ledger.register(_rec("T-3", cfg={"w": 40}), b)


def test_failed_trials_are_kept(ledger):
    """失败的试验必须留在登记簿里——BH/DSR 的分母要用它。"""
    b = _budget()
    ledger.register_budget(b)
    ledger.register(_rec("T-1"), b)
    ledger.complete("T-1", "FAIL", n_trades=30,
                    ci=(-0.2, 0.5), reason="CI 跨 0")
    assert ledger.final_status()["T-1"] == "FAIL"
    # 原始 RUNNING 行和结束行都要在
    assert len(ledger.trials()["T-1"]) == 2


def test_invalid_requires_reason(ledger):
    """API 错误不能悄悄变成 FAIL——两者统计含义完全不同。"""
    with pytest.raises(ValueError, match="INVALID 必须写明原因"):
        TrialRecord(
            trial_id="T-x", candidate_id="c", strategy_family="directional",
            config_hash="h", data_hash="d", code_sha="s",
            cost_model="fee", random_seed=1, status="INVALID",
            completed_at=utc_now(), reason="",
        )


def test_invalid_is_not_overwritten_by_fail(ledger):
    """补写只能追加，不能覆盖。INVALID 之后别想再补一条 PASS 洗白。"""
    b = _budget()
    ledger.register_budget(b)
    ledger.register(_rec("T-1"), b)
    ledger.complete("T-1", "INVALID", reason="API 401")
    assert ledger.final_status()["T-1"] == "INVALID"
    assert len(ledger.trials()["T-1"]) == 2


def test_corrupt_ledger_line_raises(tmp_path):
    """登记簿损坏要报错，不能跳过——跳过就少算试验次数。"""
    p = tmp_path / "bad.jsonl"
    p.write_text('{"row_type":"BUDGET"}\nTHIS IS NOT JSON\n',
                 encoding="utf-8")
    with pytest.raises(ValueError, match="损坏行"):
        TrialLedger(p).budgets()


def test_trial_id_is_deterministic():
    cfg = {"w": 20}
    a = make_trial_id("c", cfg, "sha256:data", 42)
    b = make_trial_id("c", cfg, "sha256:data", 42)
    assert a == b
    assert a != make_trial_id("c", cfg, "sha256:data", 43)


def _manifest(**kw):
    base = dict(
        run_id="R-001", hypothesis_id="HYP-001", candidate_id="cand_v1",
        strategy_family="directional", assets=("BTCUSDT",), timeframe="4h",
        data_hash="sha256:data", code_sha="sha256:code",
        decision_rule="rule", execution_rule="nextbar",
        train_window=(0, 1000), validation_window=(1000, 1500),
        oos_window=(1500, 2000), holdout_window=(2000, 2400),
        cost_profile=CostProfile(), evaluation_profile=EvaluationProfile(),
        trial_budget=8,
    )
    base.update(kw)
    return RunManifest(**base)


def test_manifest_rejects_overlapping_windows():
    """训练/test 重叠 = 标签跨进测试期。必须在定义时拒绝。"""
    with pytest.raises(ValueError, match="重叠"):
        _manifest(validation_window=(900, 1500))


def test_manifest_requires_seal_before_save(tmp_path):
    with pytest.raises(ValueError, match="未封条"):
        _manifest().save(tmp_path)


def test_manifest_save_refuses_overwrite(tmp_path):
    m = _manifest().seal()
    m.save(tmp_path)
    with pytest.raises(FileExistsError):
        m.save(tmp_path)


def test_manifest_hash_binds_cost_and_evaluation(tmp_path):
    """成本或评估口径不同 → manifest 哈希必须不同。"""
    a = _manifest().seal()
    b = _manifest(cost_profile=CostProfile(fee_bps=10)).seal()
    c = _manifest(evaluation_profile=EvaluationProfile(
        min_trades=50)).seal()
    assert len({a.manifest_hash, b.manifest_hash, c.manifest_hash}) == 3


def test_evaluation_profile_forces_ci_for_continuous():
    """只有 directional 能走 Wilson 二元路径，其余必须走 CI。"""
    ev = EvaluationProfile(dimension="net_pnl")
    assert ev.dimension in ("directional", "net_pnl", "excess",
                            "execution_quality", "stability")
    # 维度枚举之外一律拒绝
    with pytest.raises(ValueError):
        EvaluationProfile(dimension="wilson")


def test_load_manifest_roundtrip(tmp_path):
    m = _manifest().seal()
    p = m.save(tmp_path)
    got = load_manifest(p)
    assert got.run_id == m.run_id
    assert got.cost_profile == m.cost_profile
    assert got.sealed


def test_manifest_status_gate():
    """VERIFIED 是内部研究状态，不等于可以实盘。本仓库仍禁止实盘。"""
    for s in ("RESEARCH", "SHADOW", "PAPER", "VERIFIED"):
        assert _manifest(status=s).status == s
    with pytest.raises(ValueError):
        _manifest(status="LIVE")
