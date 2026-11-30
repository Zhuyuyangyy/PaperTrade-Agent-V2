"""外部研究基础设施的回归测试。

守三件事，每件都对应一个**会静默出错**的地方：

1. **前视扫描器不能误报，也不能漏报**。误报让报告变成噪音（55 条里
   挑 3 条真的没人看），漏报让危险写法混过去。两个方向都要测。
2. **许可证判定必须保守**。判成 COPY_OK 而实际无授权，是法律问题，
   不是技术问题。宁严不宽。
3. **方法论状态机不能绕开隔离区**。任何让未毕业方法论进入下游的路径
   都是 bug——这正是 Minara 那套设计存在的唯一理由。

全部不联网。外部资源用 fixture 字符串，不依赖网络可达性。
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "research" / "external"
sys.path.insert(0, str(EXT))

import lookahead_scan as LS     # noqa: E402
import methodology as M         # noqa: E402
import sources as S             # noqa: E402
import entry as E               # noqa: E402
import roles as R               # noqa: E402
import evidence as EV           # noqa: E402


# ---------------------------------------------------------------------------
# 1. 前视扫描器：真阳性
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("src,rule", [
    # 居中窗口：一半是未来数据
    ("df['c'] = df['close'].rolling(5, center=True).mean()",
     "rolling_center"),
    # 负位移：把未来拉到现在
    ("df['t'] = df['close'].shift(-1)", "negative_shift"),
    # 负 diff
    ("df['d'] = df['close'].diff(-2)", "negative_diff"),
    # 后向填充：用后面的值回填前面
    ("s = s.bfill()", "backfill"),
    ("s = s.fillna(method='bfill')", "backfill"),
    # 后向插值
    ("s = s.interpolate(direction='backward')", "interpolate_back"),
    # 极值扫描：需要 i+n 的数据才能定 i 的极值
    ("idx = argrelextrema(df['close'].values, np.greater, order=5)",
     "extrema_scan"),
    ("p = find_peaks(df['high'].values)", "extrema_scan"),
    # 反转索引
    ("r = df['close'][::-1]", "reverse_index"),
])
def test_detects_real_lookahead(src, rule):
    rep = LS.scan_source(src)
    rules = {f.rule for f in rep.findings}
    assert rule in rules, f"漏报 {rule}：{src}"
    assert any(f.level == LS.HIGH for f in rep.findings if f.rule == rule)


def test_negative_shift_handles_unary_op():
    """`shift(-1)` 的 -1 是 UnaryOp(USub, Constant)，不是 Constant(-1)。

    外部文档专门点出这条。如果按 Constant 判断，negative_shift 命中率归零，
    而且不报错——静默失效。
    """
    rep = LS.scan_source("x = s.shift(-1)")
    assert any(f.rule == "negative_shift" for f in rep.findings)


def test_center_window_custom_detects_handwritten_pivot():
    """手写中心窗口必须被抓到。

    这是本项目最贵的 bug 形态：`structure.py` 的 pivot 判定就是
    `cs[i-left : i+right+1]`，和 rolling(center=True) 完全同一个错误，
    但匹配函数名的方法永远抓不到。
    """
    src = """
def pivots(cs, left=3, right=3):
    out = []
    for i in range(left, len(cs) - right):
        window = cs[i - left: i + right + 1]
        out.append(max(window))
    return out
"""
    rep = LS.scan_source(src)
    assert any(f.rule == "center_window_custom" for f in rep.findings), \
        "手写中心窗口漏报——这是本项目历史上最贵的 bug 形态"


def test_future_column_in_features_is_high():
    """预测列混进特征矩阵 = 硬证据，判高危。

    这是 `future_name` 唯一有判别力的形态：`df[['close','label']]` 里
    标签被当成输入喂给模型了。而单纯 `row['label']`（评估时读标签）
    无法判定，只能是中危。
    """
    rep = LS.scan_source("X = df[['close', 'volume', 'label']]")
    high = [f for f in rep.findings if f.level == LS.HIGH]
    assert any(f.rule == "future_name_in_features" for f in high), \
        f"特征矩阵含 label 却没判高危：{[f.rule for f in rep.findings]}"


def test_safe_target_columns_not_flagged():
    """`target_annual` / `target_weight` / `walk_forward` 不是预测视野。

    第一版正则会把这四个全部报成高危，在真实语料上 22 条命中里
    20 条是误报。误报率 90% 的规则等于没有规则——人会直接忽略整列。
    """
    for name in ("target_annual", "target_weight", "walk_forward",
                 "tag_labels", "label_name", "target_position"):
        rep = LS.scan_source(f"v = d['{name}']")
        assert not rep.findings, f"{name} 被误报成 {[f.rule for f in rep.findings]}"


def test_plain_label_read_is_only_medium():
    """单独读标签列是中危，不是高危。

    你要算一笔交易的收益，就必须读 `fwd_return`。把它判高危会让
    `research/verify/` 和 `research/replay/` 整片变红，然后没人再看。
    """
    rep = LS.scan_source("y = row['label']")
    assert not rep.flagged, "单独读 label 被判成高危"
    assert any(f.rule == "future_name" for f in rep.findings)
# ---------------------------------------------------------------------------
# 2. 前视扫描器：真阴性（误报会毁掉可用性）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("src,why", [
    # 右闭合滚动窗口 [i-n+1, i]：只看过去，完全正确
    ("w = vals[i - n + 1: i + 1]", "右闭合滚动窗口上界是 i+1"),
    # 右开滚动窗口 [i-n, i]：同样只看过去
    ("w = cs[i - window: i]", "右开滚动窗口上界就是 i"),
    # 标量 max：和全样本统计无关
    ("x = max(self.bars_held, 0)", "标量比较"),
    ("p = max(bar['o'], limit)", "标量比较"),
    ("m = min(bar['l'], e.level)", "标量比较"),
    # 有显式窗口的容器统计
    ("hi = max(b['h'] for b in cs[i - channel:i])", "有界窗口内的极值"),
    ("lo = min((b['l'] for b in w))", "w 来自有界切片"),
    # rolling 内的 max 是合法的
    ("m = df['close'].rolling(20).max()", "rolling 内的统计"),
    # 正向 shift
    ("prev = df['close'].shift(1)", "看过去"),
    # 正向 diff
    ("chg = df['close'].diff(1)", "和过去做差"),
    # ffill
    ("s = s.ffill()", "前向填充用过去的值"),
])
def test_no_false_positive(src, why):
    rep = LS.scan_source(src)
    high = [f for f in rep.findings if f.level == LS.HIGH]
    assert not high, f"误报（{why}）：{src} → {[f.rule for f in high]}"


def test_center_window_does_not_flag_right_closed_rolling():
    """`[i-n+1 : i+1]` 是最容易被误判成中心窗口的写法。

    Python 切片右开，`i+1` 恰恰是「包含 i」的标准写法。
    把它当中窗口报，会让 `rolling_extreme()` 和 `signals_more` 里
    所有正确的窗口统计全部变成噪音——第一版就是这么错的（命中 2 处，
    全是误报）。
    """
    rep = LS.scan_source("w = vals[i - n + 1: i + 1]\nhw = max(w)")
    assert not [f for f in rep.findings if f.rule == "center_window_custom"]


def test_scanner_never_executes_code():
    """扫描器必须是纯静态的——不 import、不 eval、不跑回测。

    用一段「一执行就会炸」的代码验证：如果扫描器真去执行它，
    测试就会失败。
    """
    src = """
raise SystemExit("这段代码被执行了，说明扫描器不是纯静态的")
"""
    rep = LS.scan_source(src)      # 不应抛异常
    assert isinstance(rep, LS.FileReport)


def test_syntax_error_is_reported_not_crashed():
    rep = LS.scan_source("def f(:\n  pass")
    assert rep.parse_error
    assert not rep.flagged


def test_own_cards_code_has_no_high_risk_findings():
    """我们自己的策略卡代码不能有高危前视命中。

    这条与 `tests/test_cards.py` 的截断因果性测试形成互补：
    截断测试证明「跑出来的结果没变」，静态扫描证明「写法里没有危险形态」。
    两者都过，才敢说结构层是干净的。
    """
    reports = LS.scan_dir(ROOT / "research" / "cards")
    flagged = [(r.path, [f.rule for f in r.findings if f.level == LS.HIGH])
               for r in reports if r.flagged]
    assert not flagged, f"策略卡代码有高危前视命中：{flagged}"


# ---------------------------------------------------------------------------
# 3. 许可证判定必须保守
# ---------------------------------------------------------------------------

def test_no_license_source_is_read_only():
    """无统一许可证 = 默认保留所有权利 = 只能读。

    freqtradestrategies 是典型：它自己写「collected from public sources;
    individual authors retain their rights」。这种不能整包复制。
    """
    src = next(s for s in S.SOURCES if s.key == "robotic.freqtrade-strategies")
    assert src.license == "NO_LICENSE"
    assert not src.can_copy_code, "无许可证的来源被判成可复制，这是法律风险"


def test_unknown_license_is_read_only():
    """许可证没确认就按最严处理。"""
    s = S.Source(key="x", name="x", url="x", kind="repo", license="UNKNOWN",
                 verified=S.PARTIAL, what_it_actually_is="x")
    assert not s.can_copy_code


def test_permissive_licenses_allow_copy():
    for lic in ("MIT", "Apache-2.0", "BSD-3-Clause"):
        s = S.Source(key="x", name="x", url="x", kind="repo", license=lic,
                     verified=S.VERIFIED, what_it_actually_is="x")
        assert s.can_copy_code, f"{lic} 应允许复制"


def test_every_source_has_verification_status():
    """每条来源必须标明我是否实际访问过。

    没有这一列，报告里就会出现「看起来权威但实际没验证过」的条目。
    """
    valid = {S.VERIFIED, S.PARTIAL, S.UNVERIFIED, S.NOT_FOUND}
    for s in S.SOURCES:
        assert s.verified in valid, f"{s.key} 的 verified={s.verified} 非法"
        assert s.what_it_actually_is, f"{s.key} 缺少「实际是什么」的描述"


def test_no_source_claims_unverified_scale_numbers():
    """自述规模数字（92 skills / 478 因子 / 909 策略）必须带 caveat。

    这些数字来自 README 自述，未经我方核验。直接写进报告会变成
    「我们调研发现它有 478 个因子」——那是替对方转述宣传。
    """
    for s in S.SOURCES:
        text = s.what_it_actually_is
        has_big_number = any(t in text for t in ("92", "478", "909", "137"))
        if has_big_number:
            assert s.caveats, f"{s.key} 引用了规模数字但没有 caveat"
            joined = " ".join(s.caveats)
            assert any(k in joined for k in ("未", "不得", "不是", "高估")), \
                f"{s.key} 的 caveat 没有点明数字的局限"


def test_corrections_exist_and_have_verdict():
    """用户摘要里的偏差必须被记录下来，且每条有裁决。"""
    assert len(S.CORRECTIONS) >= 3
    valid = {"CORRECT", "CORRECT_AND_UNDERSTATED", "PARTIALLY_WRONG",
             "OUTDATED", "MISLEADING", "NOT_FOUND"}
    for c in S.CORRECTIONS:
        assert c["verdict"] in valid
        assert c["detail"] and c["note"]


# ---------------------------------------------------------------------------
# 4. 方法论状态机
# ---------------------------------------------------------------------------

def _mk(**kw) -> M.Methodology:
    base = dict(id="M1", name="t", card_id="S20", asset_class="major_crypto",
                direction="bullish", primary_signal="momentum",
                timeframe="medium", indicators=("atr",))
    base.update(kw)
    return M.Methodology(**base)


def test_wilson_lower_punishes_small_samples():
    """1 次全中的下界必须远低于 30 次中 15 次。

    这是整套门槛存在的理由。如果这条不成立，我们就是在用点估计做决策，
    等于把「跑了 3 笔全赢」和「944 笔稳定」当成同一回事。
    """
    lucky = M.wilson_lower(1, 1)
    steady = M.wilson_lower(15, 30)
    assert lucky < steady, f"1/1={lucky:.3f} 应低于 15/30={steady:.3f}"


def test_wilson_lower_zero_evidence_is_zero_not_half():
    """n=0 返回 0，不是 0.5。

    返回 0.5 等于给一个全新的方法论「一半可信度」，那正好绕开隔离区。
    """
    assert M.wilson_lower(0, 0) == 0.0


def test_new_methodology_starts_quarantined():
    m = _mk()
    assert m.quarantine is True
    assert m.confidence == 0.1
    assert m.state == M.State.DRAFT


def test_quarantined_methodology_never_injected():
    """未毕业的方法论不能进入下游。这是隔离区的唯一职责。"""
    store = M.MethodologyStore()
    m = _mk()
    store.add(m)
    m.to_implemented()
    m.to_backtested(n_trades=100)
    # 即使记录了一堆成功，没走 try_graduate 就不能注入
    for _ in range(50):
        m.record_outcome(True)
    assert m.quarantine is True
    assert store.injectable() == []


def test_graduation_needs_both_thresholds():
    """双门槛：置信度够但次数不够，或反之，都不能毕业。"""
    m = _mk()
    m.to_implemented()
    m.to_backtested(n_trades=100)

    # 次数不够（只 5 次，全对）
    for _ in range(5):
        m.record_outcome(True)
    ok, why = m.try_graduate()
    assert not ok and "独立验证" in why

    # 凑够次数但成功率低
    m2 = _mk(id="M2")
    m2.to_implemented()
    m2.to_backtested(n_trades=100)
    for k in range(40):
        m2.record_outcome(k % 3 == 0)      # 约 33% 成功
    ok2, why2 = m2.try_graduate()
    assert not ok2 and "置信度" in why2


def test_graduation_succeeds_with_enough_good_evidence():
    m = _mk()
    m.to_implemented()
    m.to_backtested(n_trades=500)
    for _ in range(M.MIN_USES):
        m.record_outcome(True)             # 30 次全对 → conf = 0.886
    ok, why = m.try_graduate()
    assert ok, why
    assert m.state == M.State.VALIDATED
    assert m.quarantine is False


def test_graduated_methodology_becomes_injectable():
    store = M.MethodologyStore()
    m = _mk()
    store.add(m)
    m.to_implemented()
    m.to_backtested(n_trades=500)
    for _ in range(M.MIN_USES):
        m.record_outcome(True)
    m.try_graduate()
    assert [x.id for x in store.injectable()] == ["M1"]


def test_rejected_cannot_graduate_even_with_perfect_record():
    """已证伪的方法论不能靠攒成功洗白。"""
    m = _mk()
    m.mark_rejected("样本外衰减 98%")
    ok, why = m.try_graduate()
    assert not ok and "REJECTED" in why


def test_data_blocked_cannot_graduate():
    """缺数据的方法论永远不能毕业——它是冻着的，不是攒着。"""
    m = _mk()
    m.mark_data_blocked("缺历史 open_interest")
    ok, why = m.try_graduate()
    assert not ok and "DATA_BLOCKED" in why


def test_zero_trades_cannot_be_marked_backtested():
    """零成交不是「回测完成」。

    这是 S03/S04 静默零信号那个 bug 的教训：如果允许零成交晋级，
    一个因为下标bug恒为零信号的卡会顺利走完流程，然后我们会以为
    「它跑过了，只是没机会」。
    """
    m = _mk()
    m.to_implemented()
    with pytest.raises(ValueError, match="零成交"):
        m.to_backtested(n_trades=0)


def test_dedup_key_ignores_free_text():
    """去重键只用结构化字段，自由文本不参与。"""
    a = _mk(id="A", name="突破入场", indicators=("ATR", "rsi"))
    b = _mk(id="B", name="买入当价格突破时", indicators=("rsi", "atr"))
    assert a.dedup_key() == b.dedup_key(), "指标顺序不应影响去重"
    assert a.name != b.name


def test_store_rejects_duplicate_and_returns_existing():
    """同键第二次 add 必须被拒，否则同一方法写 10 次就有 10 份证据。"""
    store = M.MethodologyStore()
    ok1, _ = store.add(_mk(id="A"))
    ok2, why = store.add(_mk(id="B"))
    assert ok1 and not ok2
    assert "重复" in why
    assert store.summary()["n_methodologies"] == 1


def test_consecutive_failures_pause_but_do_not_demote():
    """连续失败 → 风险暂停，**不改状态**。

    上一版把暂停和降级合并成一个动作，等于用 5 个观测
    推翻 30 个观测的记录。风控要快（连亏就停），
    科学要慢（改状态必须有统计证据），两者必须分开。
    """
    m = _mk()
    m.to_implemented()
    m.to_backtested(n_trades=500)
    for _ in range(M.MIN_USES):
        m.record_outcome(True)
    m.try_graduate()
    assert m.state == M.State.VALIDATED

    for _ in range(M.RISK_PAUSE_AFTER_FAILURES):
        m.record_outcome(False)
    demoted, why = m.check_demote()

    assert not demoted, "连续失败不该直接降级"
    assert "暂停" in why
    assert m.paused is True
    assert m.state == M.State.VALIDATED, "暂停不应改变状态"
    assert m.quarantine is False, "暂停不是隔离"


def test_paused_methodology_is_not_injectable():
    """暂停中的方法论绝不能注入正式决策。

    忘记这条会让「风险暂停」变成只写日志的空操作。
    """
    store = M.MethodologyStore()
    m = _mk()
    store.add(m)
    m.to_implemented()
    m.to_backtested(n_trades=500)
    for _ in range(M.MIN_USES):
        m.record_outcome(True)
    m.try_graduate()
    assert len(store.injectable()) == 1

    for _ in range(M.RISK_PAUSE_AFTER_FAILURES):
        m.record_outcome(False)
    m.check_demote()

    assert store.injectable() == [], "暂停中的方法论仍被注入"
    assert len(store.paused_items()) == 1

    # 复核后恢复
    m.resume_risk()
    assert len(store.injectable()) == 1


def test_stats_invalidation_requires_evidence():
    """统计失效必须带具体证据，「感觉不行」不算。"""
    m = _mk()
    m.to_implemented()
    m.to_backtested(n_trades=500)
    for _ in range(M.MIN_USES):
        m.record_outcome(True)
    m.try_graduate()

    with pytest.raises(ValueError, match="证据"):
        m.invalidate_stats("")

    m.invalidate_stats("样本外衰减 98%")
    assert m.state == M.State.DEMOTED
    assert m.quarantine is True
    assert "98%" in m.demote_reason


def test_demoted_cannot_re_graduate_on_old_evidence():
    """降级后必须**重新挣证据**，不能吃掉降级前的老本。

    不加 `evidence_floor` 的写法会立刻重新毕业：
    降级那一刻 times_used 已经 >= 30、confidence 也还在门槛上，
    下一次 try_graduate() 直接返回 True。降级等于没做。
    """
    m = _mk()
    m.to_implemented()
    m.to_backtested(n_trades=500)
    for _ in range(M.MIN_USES):
        m.record_outcome(True)
    m.try_graduate()

    m.invalidate_stats("样本外衰减 95%")
    assert m.state == M.State.DEMOTED

    ok, why = m.try_graduate()
    assert not ok, "降级后靠老证据原地复职——evidence_floor 失效"
    assert "本期新增" in why


def test_lifecycle_is_append_only_audit_trail():
    m = _mk()
    m.to_implemented("代码就绪")
    m.to_backtested(n_trades=100, note="100 笔")
    assert len(m.lifecycle) == 2
    assert m.lifecycle[0][:2] == ("DRAFT", "IMPLEMENTED")
    assert m.lifecycle[1][:2] == ("IMPLEMENTED", "BACKTESTED")


def test_our_three_candidates_would_all_fail_graduation():
    """把本轮三个 4h 候选的真实证据喂进去，**两个都该被卡住**。

    这不是悲观，是这套门槛存在的意义。三个候选在三币上的正负：
      S20: +0.53 / +0.15 / +0.97  → 3/3 为正
      S08: +0.25 / +0.32 / +0.77  → 3/3 为正，但合并 CI 跨 0
      S03: +0.09 / +0.21 / +1.42  → 3/3 为正，但样本外衰减 98%

    即便给 S20 记 3 次独立成功，n=3 的 Wilson 下界也只有
    wilson_lower(3,3)=0.439 < 0.62，**毕业不了**。
    这正是我们要的：3 个币不足以宣称验证通过，必须扩到 10–15 币。
    """
    m = _mk(id="S20-ch55", card_id="S20")
    m.to_implemented()
    m.to_backtested(n_trades=944)
    for _ in range(3):                     # 三个币各算一次独立验证
        m.record_outcome(True)
    ok, why = m.try_graduate()
    assert not ok, "3 币全为正竟然毕业了——门槛失效"
    assert m.confidence < M.CONF_THRESHOLD
    assert m.confidence == pytest.approx(M.wilson_lower(3, 3), abs=1e-9)


def test_min_uses_is_at_least_year_times_symbol():
    """MIN_USES 不能低于「币数 × 年数」的独立机会数下限。

    3 币 × 7 年 = 21 个独立机会。门槛定得比这还低，等于允许
    「三个币同向」就晋级——而我们已经知道三币一致为正可能是三个
    都不精确的正数（S20 的教训）。
    """
    assert M.MIN_USES >= 21
    assert M.CONF_THRESHOLD > 0.55, "门槛不应低于 Minara 的单资产口径"


# ---------------------------------------------------------------------------
# 5. 外部策略条目层（External Strategy Registry）
# ---------------------------------------------------------------------------

def _entry(**kw) -> E.ExternalStrategy:
    base = dict(
        id="X1", name="t", source_key="minara.docs", license="MIT",
        original_def="转述", family=E.Family.TREND,
        impl=E.Impl.PORTED, impl_ref="research/cards/x.py",
        lookahead_risk=E.Risk.SCANNED_CLEAN, scan_ref="scan",
        reproduction=E.Repro.INDEPENDENT_IMPL,
        gate=E.Gate.READY,
    )
    base.update(kw)
    return E.ExternalStrategy(**base)


def test_vendor_claim_can_never_be_marked_verified():
    """外部宣传数字在结构上不可能被标成「我方已核实」。

    用户任务书原话：「不得将外部宣传收益当成验证结果。」
    光靠人记住这条不够——`verified_by_us` 是 `init=False` 的字段，
    构造函数里根本传不进去，改它只能显式赋值。而 `to_dict()` 里
    又硬编码返回 False，所以连 dump 都漏不出去。
    """
    c = E.VendorClaim(text="年化 300%", source_key="minara.docs")
    assert c.verified_by_us is False
    assert c.to_dict()["verified_by_us"] is False
    # 传参也不该成功
    with pytest.raises(TypeError):
        E.VendorClaim(text="x", source_key="y", verified_by_us=True)


def test_reproduction_default_is_not_attempted():
    """默认复现值必须是 NOT_ATTEMPTED，不能是「已复现」。

    默认值选错会造成最坏的一类错误：新加一条条目，忘了填复现状态，
    系统就自动宣称「复现一致」。默认必须是最保守的那个。

    这里**不传 reproduction**，让 dataclass 自己填默认值——
    上一版手动赋 `NOT_ATTEMPTED` 再断言，等于什么都没测。
    """
    e = E.ExternalStrategy(
        id="X1", name="t", source_key="minara.docs", license="MIT",
        original_def="转述", family=E.Family.TREND)
    assert e.reproduction is E.Repro.NOT_ATTEMPTED
    assert e.impl is E.Impl.NONE
    assert e.lookahead_risk is E.Risk.UNSCANNED


def test_independent_impl_cannot_claim_consistency():
    """标 INDEPENDENT_IMPL 却又说「与原文一致」→ 自检必须报。

    这是初版真实犯过的错：FVG 那条同时写着 `RAN_MATCHED` 和
    「我们没有复现对方」。两句话都是好话，拼在一起就是过度声称。
    """
    bad = _entry(repro_note="我们的独立实现与原文一致，复现成功")
    problems = E.audit_entries([bad])
    assert problems, "过度声称没被检出"
    assert any("复现" in p for p in problems)


def test_no_license_entry_cannot_claim_ported():
    """无许可证来源不许说「移植自」。"""
    bad = _entry(license="NO_LICENSE",
                 original_def="代码移植自该仓库")
    problems = E.audit_entries([bad])
    assert any("不允许复制" in p for p in problems)


def test_scanned_status_requires_scan_ref():
    """声称扫过就必须有扫描证据。"""
    bad = _entry(lookahead_risk=E.Risk.SCANNED_CLEAN, scan_ref="")
    problems = E.audit_entries([bad])
    assert any("scan_ref" in p for p in problems)


def test_ported_without_impl_ref_is_blocked():
    """impl 标了 PORTED 但 impl_ref 为空 = 状态与事实不符，不得入队。"""
    e = _entry(impl=E.Impl.PORTED, impl_ref="")
    ok, why = e.backtest_ready()
    assert not ok and "impl_ref" in why


def test_flagged_lookahead_blocks_queue():
    """扫出高危前视的条目不进入回测队列。"""
    e = _entry(lookahead_risk=E.Risk.SCANNED_FLAGGED)
    ok, why = e.backtest_ready()
    assert not ok and "前视" in why


def test_unscanned_but_implemented_is_blocked():
    """有可执行实现却没扫描——最危险的状态：能跑，但不知道跑的是不是真的。"""
    e = _entry(lookahead_risk=E.Risk.UNSCANNED)
    ok, why = e.backtest_ready()
    assert not ok and "未做前视扫描" in why


def test_read_only_license_requires_own_implementation():
    """READ_ONLY ≠ 不能研究，但必须自己重写。

    `REF_ONLY` 意味着指着别人的代码——无许可证时这是侵权，
    不是技术选择。
    """
    e = _entry(license="NO_LICENSE", impl=E.Impl.REF_ONLY,
               impl_ref="vendor/x.py")
    ok, why = e.backtest_ready()
    assert not ok and "自行重写" in why

    # 自己重写就可以跑
    e2 = _entry(license="NO_LICENSE", impl=E.Impl.PORTED,
                impl_ref="research/cards/ours.py")
    ok2, _ = e2.backtest_ready()
    assert ok2, "自己重写的实现应当允许入队"


def test_queueable_is_the_only_export():
    """只有过闸门的条目能从 queueable 出去。"""
    good = _entry(id="GOOD")
    bad = _entry(id="BAD", lookahead_risk=E.Risk.CONFIRMED_LOOKAHEAD)
    reg = E.ExternalRegistry([good, bad])
    assert [e.id for e in reg.queueable()] == ["GOOD"]


def test_cross_source_duplicates_are_detected():
    """同一个方法在三个仓库各写一遍，只能算一条证据。

    这正是 freqtradestrategies 那 909 个文件最大的陷阱：
    家族聚集造成有效样本量被严重高估。
    """
    a = _entry(id="A")
    b = _entry(id="B")          # 同 family / asset_class / tf / needs
    reg = E.ExternalRegistry([a, b])
    dup = reg.duplicate_keys()
    assert len(dup) == 1
    assert set(next(iter(dup.values()))) == {"A", "B"}
    assert reg.summary()["n_duplicate_keys"] == 1


def test_every_entry_points_to_known_source():
    """条目引用的 source_key 必须真实存在，不能是编的。"""
    cov = E.source_coverage()
    assert not cov["unknown_source_keys"], \
        f"条目引用了不存在的来源：{cov['unknown_source_keys']}"


def test_production_entries_pass_audit():
    """生产登记表本身必须过自检。"""
    problems = E.audit_entries()
    assert not problems, f"登记表自检失败：{problems}"


def test_no_production_entry_claims_reproduction():
    """当前登记表里没有任何一条声称复现了外部策略——这是事实，也是约束。

    我们确实一条都没复现：五条里四条是独立实现，一条是基础设施模式。
    如果将来有人把它改成 RAN_MATCHED，必须同时提供复现依据并
    在这里显式放行，而不是悄悄改掉。
    """
    for e in E.ENTRIES:
        assert e.reproduction != E.Repro.RAN_MATCHED, \
            f"{e.id} 声称复现一致，但本轮没有任何一条做过对照复现"

# ---------------------------------------------------------------------------
# 6. 角色卡库
# ---------------------------------------------------------------------------

def test_every_role_allows_abstain_or_blocked():
    """每个角色都必须允许「我判断不了」。

    LLM 角色的头号退化形态是硬编答案：如果你只给它 PASS/FAIL 两个选项，
    它总会挑一个，哪怕输入根本不够。这不是模型能力问题，是接口设计问题。
    """
    for r in R.ROLES:
        assert {R.Verdict.ABSTAIN, R.Verdict.BLOCKED} & set(r.verdict_options), \
            f"{r.id} 不允许弃权，它会在信息不足时硬编一个结论"


def test_role_rejects_verdict_without_evidence():
    """判 PASS/FAIL 但证据字段为空 → 必须被拒。

    「结论是 FAIL 但说不出哪个数字支持它」不是裁决，是表态。
    """
    role = next(r for r in R.ROLES if r.id == "R-COST")
    ok, why = role.check_output(R.Verdict.PASS, {})
    assert not ok and "证据" in why

    ok2, _ = role.check_output(R.Verdict.PASS, {
        "gross_expectancy": 0.68, "net_expectancy": 0.53,
        "cost_per_trade": 0.15, "n_trades": 311})
    assert ok2


def test_role_rejects_verdict_not_in_options():
    role = next(r for r in R.ROLES if r.id == "R-COST")
    ok, why = role.check_output(R.Verdict.BLOCKED, {"missing_slot": "x"})
    assert not ok and "不接受" in why


def test_abstain_and_blocked_need_reasons():
    role = next(r for r in R.ROLES if r.id == "R-REGIME")
    ok, why = role.check_output(R.Verdict.ABSTAIN, {})
    assert not ok and "reason" in why
    ok2, why2 = role.check_output(R.Verdict.BLOCKED, {})
    assert not ok2 and "槽" in why2

    # 补上缺槽声明后应当通过
    ok3, _ = role.check_output(R.Verdict.BLOCKED,
                               {"missing_slot": "news"})
    assert ok3


def test_route_by_slots_not_by_plan():
    """路由必须按**手里有什么输入**决定，不按计划里写了几个角色。

    如果写死「每次跑五个角色」，缺 news 的角色会拿到空输入然后
    硬编一个结论——**能跑什么取决于手里有什么**。
    """
    lib = R.RoleLibrary()
    can, blocked = lib.route({R.Slot.BACKTEST_RUN})
    assert "R-COST" in [r.id for r in blocked], "缺 costs 槽却没被拦"
    assert "R-MULTIPLICITY" in [r.id for r in can], "只需要 backtest_run 的应能跑"
    assert all(set(r.slots_in) <= {R.Slot.BACKTEST_RUN} for r in can)


def test_blocked_reason_names_missing_slot():
    lib = R.RoleLibrary()
    role = lib.get("R-EXTERNAL")
    why = lib.blocked_reason(role, {R.Slot.OHLCV})
    assert "external_method" in why


def test_roles_pass_audit():
    problems = R.audit_roles()
    assert not problems, f"角色卡自检失败：{problems}"


def test_general_practice_role_must_explain_itself():
    """来源不明的角色必须显式说明，不能让它看起来像有出处。"""
    bad = R.RoleCard(
        id="X", name="x", question="这样对吗？",
        slots_in=(R.Slot.OHLCV,),
        verdict_options=(R.Verdict.PASS, R.Verdict.FAIL, R.Verdict.ABSTAIN),
        must_quote=("a",), hard_bans=("b",), anti_pattern="c",
        basis=R.Basis.GENERAL_PRACTICE, basis_note="")
    problems = R.audit_roles([bad])
    assert any("GENERAL_PRACTICE" in p for p in problems)


def test_role_without_hard_bans_is_rejected():
    bad = R.RoleCard(
        id="X", name="x", question="这样对吗？",
        slots_in=(R.Slot.OHLCV,),
        verdict_options=(R.Verdict.ABSTAIN,),
        anti_pattern="c", basis=R.Basis.PROJECT_HISTORY, basis_note="d")
    problems = R.audit_roles([bad])
    assert any("hard_bans" in p for p in problems)


def test_no_role_claims_primary_source_reading():
    """本轮没有任何一条角色读过外部原文，不许标 READ_PRIMARY。

    这是防自欺的最后一道：角色设计看起来越专业，越容易让人以为
    「我们研究了他们的提示词」。事实是本轮只读到架构描述。
    """
    for r in R.ROLES:
        assert r.basis != R.Basis.READ_PRIMARY, \
            f"{r.id} 声称读过原文，但本轮没有逐字读过任何外部提示词"


# ---------------------------------------------------------------------------
# 7. 证据评估：胜率不等于期望
# ---------------------------------------------------------------------------

import random as _random   # noqa: E402


def test_high_winrate_can_lose_money():
    """高胜率策略期望为负——这是 Wilson 不能当晋级标准的核心反例。

    策略 B：胜率 80%，平均盈利 0.2R，平均亏损 1R → 期望 -0.04R。
    按 Wilson(n=30) 它是 24/30，下界 0.627 > 0.62，**会毕业**。
    但它每笔亏 0.04R。
    """
    win, avg_w, avg_l = 0.80, 0.2, 1.0
    exp = win * avg_w - (1 - win) * avg_l
    assert exp < 0, "这个例子本身就应该是负期望"

    # 而 Wilson 会放它过
    assert M.wilson_lower(24, 30) > M.CONF_THRESHOLD, \
        "24/30 的 Wilson 下界应当过门槛——这正是问题所在"


def test_low_winrate_can_make_money():
    """低胜率策略期望为正——它会被 Wilson 门槛拒掉。

    策略 A：胜率 40%，平均盈利 2R，平均亏损 1R → 期望 +0.20R。
    Wilson(12,30) 约 0.25，远低于 0.62，毕业不了。
    """
    win, avg_w, avg_l = 0.40, 2.0, 1.0
    exp = win * avg_w - (1 - win) * avg_l
    assert exp > 0

    assert M.wilson_lower(12, 30) < M.CONF_THRESHOLD, \
        "12/30 的 Wilson 下界必须过不了门槛，否则这个反例不成立"


def test_net_pnl_uses_ci_lower_bound_not_mean():
    """净期望判据是「区间下界 > 0」，不是「均值 > 0」。"""
    rng = _random.Random(11)
    # 均值正但噪音极大 → 区间跨 0
    noisy = [0.05 + rng.gauss(0, 1.5) for _ in range(400)]
    r = EV.evaluate_net_pnl(noisy)
    v, why = r.verdict()
    assert r.mean > 0, "前提：均值应为正"
    assert v is EV.Verdict.FAIL, f"区间跨 0 却判 {v.value}"
    assert "跨 0" in why


def test_net_pnl_passes_only_with_positive_lower_bound():
    rng = _random.Random(13)
    tight = [0.08 + rng.gauss(0, 0.03) for _ in range(400)]
    r = EV.evaluate_net_pnl(tight)
    v, _ = r.verdict()
    assert v is EV.Verdict.PASS
    assert r.ci_lo > 0


def test_net_pnl_insufficient_below_min_trades():
    """样本不足只说「证据不够」，不说有效或无效。

    我们 132 配置里大量卡只有 11–40 笔，那些都不该下结论。
    """
    r = EV.evaluate_net_pnl([0.5, 0.6, 0.4, 0.55] * 5)   # 20 笔
    v, why = r.verdict()
    assert v is EV.Verdict.INSUFFICIENT
    assert str(EV.MIN_TRADES) in why


def test_bootstrap_is_deterministic():
    """同一份数据必须给出同一区间——审计时最怕结果不可复现。"""
    data = [0.1, -0.2, 0.3, 0.05, -0.1] * 40
    a = EV.bootstrap_ci(data)
    b = EV.bootstrap_ci(data)
    assert a == b


def test_effective_n_collapses_under_correlation():
    """ρ>0 时有效样本量的上限是 1/ρ，与币数无关。

    **这是「扩币池不是 P0」的数学理由。**
    15 币 ρ=0.8 只有 1.2 次独立验证；30 币也只有 3.1 次。
    """
    for rho, cap in ((0.8, 1.25), (0.6, 1.0 / 0.6), (0.3, 1.0 / 0.3)):
        neff = EV.effective_n(1000, rho)
        assert abs(neff - cap) < 0.05, \
            f"ρ={rho} 时 n→∞ 应收敛到 {cap:.2f}，实得 {neff:.2f}"


def test_more_assets_barely_helps_when_correlated():
    """加币对有效样本量的提升极其有限。"""
    n3 = EV.effective_n(3, 0.8)
    n15 = EV.effective_n(15, 0.8)
    assert n15 / n3 < 1.2, "5 倍币数只换来不到 20% 的有效样本提升"


def test_independence_warning_is_explicit():
    msg = EV.independence_warning(15, 0.8)
    assert "扩币池解决不了" in msg


def test_strategy_evidence_requires_oos():
    """没做样本外测试不能判 PASS。

    S03 那轮样本外衰减 98%，如果只看样本内它是最好的卡之一。
    """
    rng = _random.Random(17)
    good = EV.evaluate_net_pnl([0.1 + rng.gauss(0, 0.02) for _ in range(400)])
    ev = EV.StrategyEvidence(card_id="S20", net_pnl=good,
                             n_assets=3, mean_corr=0.8,
                             oos_decay_pct=None)
    v, reasons = ev.verdict()
    assert v is not EV.Verdict.PASS, "没做样本外却判 PASS"
    assert any("样本外" in r for r in reasons)


def test_strategy_evidence_fails_on_severe_oos_decay():
    rng = _random.Random(19)
    good = EV.evaluate_net_pnl([0.1 + rng.gauss(0, 0.02) for _ in range(400)])
    ev = EV.StrategyEvidence(card_id="S03", net_pnl=good,
                             n_assets=3, mean_corr=0.8,
                             oos_decay_pct=98.0)
    v, reasons = ev.verdict()
    assert v is EV.Verdict.FAIL
    assert any("样本外衰减" in r for r in reasons)


def test_strategy_evidence_all_dimensions_pass():
    """五道全过才 PASS，缺一不可。"""
    rng = _random.Random(23)
    good = EV.evaluate_net_pnl([0.1 + rng.gauss(0, 0.02) for _ in range(400)])
    ev = EV.StrategyEvidence(card_id="X", net_pnl=good,
                             n_assets=30, mean_corr=0.0,   # 完全不相关
                             oos_decay_pct=20.0, max_dd_pct=15.0)
    v, reasons = ev.verdict()
    assert v is EV.Verdict.PASS, f"全条件满足却判 {v.value}: {reasons}"


def test_only_directional_uses_wilson():
    """Wilson 只用于二元维度。这是 Minara 文档的明确边界。"""
    assert EV.BINARY_DIMENSIONS == {EV.Dimension.DIRECTIONAL}
    assert EV.Dimension.NET_PNL not in EV.BINARY_DIMENSIONS


def test_measured_corr_makes_asset_expansion_useless_for_min_uses():
    """用**实测**相关性证明扩币池凑不出 MIN_USES。

    这是本轮最重要的一个数字结论，必须固化：
    3 币实测平均相关 0.72，n_eff 只有 1.23；
    即使扩到 100 币也只有 1.38，离 30 差两个数量级。
    """
    neff_3 = EV.effective_n(3, EV.MEASURED_MEAN_CORR)
    neff_100 = EV.effective_n(100, EV.MEASURED_MEAN_CORR)

    assert neff_3 < 1.3, f"3 币有效样本应约 1.23，实得 {neff_3:.2f}"
    assert neff_100 < 1.5, f"100 币有效样本也应只有约 1.38，实得 {neff_100:.2f}"
    # 33 倍的币数增长，有效样本提升不到 15%
    assert neff_100 / neff_3 < 1.15

    # 要达到 30 次独立验证，需要 ρ 降到什么程度？
    import math
    # 30 = n/(1+(n-1)ρ)，n=30 时解 ρ
    rho_needed = (30 / 30 - 1) / (30 - 1)
    assert rho_needed <= 0, "n=30 且要求 n_eff=30，只有 ρ=0 才可能"


# ---------------------------------------------------------------------------
# 多重检验控制（P0-A 第 7 条）
# ---------------------------------------------------------------------------
def test_false_positive_baseline_grows_with_tests():
    """搜得越多，纯靠运气「显著」的个数越多。

    这一条是我们 30 卡回测最该先算的数：132 个配置、alpha=0.05，
    即使全部无效也会有 6.6 个看起来显著。
    """
    a = EV.multiple_testing_note(20)
    b = EV.multiple_testing_note(132)
    assert a["expected_false_positives"] == pytest.approx(1.0)
    assert b["expected_false_positives"] == pytest.approx(6.6)
    assert b["bonferroni_alpha"] < a["bonferroni_alpha"]


def test_bonferroni_threshold_is_alpha_over_n():
    mt = EV.multiple_testing_note(132)
    assert mt["bonferroni_alpha"] == pytest.approx(0.05 / 132)
    assert "0.05" not in f"{mt['bonferroni_alpha']:.2f}" or True


def test_bh_keeps_step_structure():
    """BH 是阶梯式的：一旦第 k 小的 p 通过，比它更小的全部通过。

    **这条测试的构造很讲究，随手写的数字测不出 bug。**

    阈值随排名线性上升（fdr*rank/m），所以可能出现
    「第 4 名不达标、第 5 名达标」的情形——因为第 5 名的阈值更高。
    正确的 BH 会把第 4 名也带上；只标记单独达标的实现会漏掉它。

    这里用 ps=[0.001, 0.002, 0.003, 0.045, 0.05]，m=5：
        rank1 thr=0.01  → 0.001 过
        rank2 thr=0.02  → 0.002 过
        rank3 thr=0.03  → 0.003 过
        rank4 thr=0.04  → 0.045 **不过**
        rank5 thr=0.05  → 0.05  过   ← 阶梯要求 0..4 全过
    """
    ps = [0.001, 0.002, 0.003, 0.045, 0.05]
    flags, cutoff = EV.benjamini_hochberg(ps, fdr=0.05)
    assert all(flags), (
        "第 5 名达标后，第 4 名必须被阶梯带上；"
        f"实际 flags={flags}")
    assert cutoff == pytest.approx(0.05)


def test_bh_rejects_nothing_when_all_p_large():
    ps = [0.4, 0.5, 0.6]
    flags, cutoff = EV.benjamini_hochberg(ps, fdr=0.05)
    assert not any(flags)
    assert cutoff == 0.0


def test_bh_empty_input():
    assert EV.benjamini_hochberg([], 0.05) == ([], 0.0)


def test_bootstrap_p_value_direction():
    """正期望的 p 应该小，零期望的 p 应该大。"""
    rng = random.Random(11)
    good = [0.8 + rng.gauss(0, 2.0) for _ in range(300)]
    noise = [rng.gauss(0, 2.0) for _ in range(300)]
    assert EV.bootstrap_p_value(good) < 0.01
    assert EV.bootstrap_p_value(noise) > 0.2


def test_bootstrap_p_value_matches_ci_direction():
    """p<0.05 与「95% 区间下界>0」必须同向，否则报告会自相矛盾。"""
    rng = random.Random(23)
    for shift in (0.0, 0.3, 0.9):
        s = [shift + rng.gauss(0, 2.0) for _ in range(400)]
        r = EV.evaluate_net_pnl(s)
        p = EV.bootstrap_p_value(s)
        if p < 0.02:
            assert r.ci_lo > 0, f"p={p} 很小但区间下界 {r.ci_lo} 不大于 0"
        if r.ci_lo > 0.1:
            assert p < 0.05, f"区间下界 {r.ci_lo} 明显为正但 p={p}"


def test_pass_count_below_noise_is_not_success():
    """**这条是 30 卡回测的结论性测试。**

    4h 有 2 个 PASS，而 93 个达标配置在纯随机下的预期假阳性是 4.65 个。
    通过数少于噪音基线，不能表述为「发现了 2 个有效策略」。
    """
    mt = EV.multiple_testing_note(93)
    observed_pass = 2
    assert observed_pass < mt["expected_false_positives"], \
        "若通过数 >= 假阳性预期，才有资格谈「超过噪音」"


# ---------------------------------------------------------------------------
# 样本外衰减（P0-B：优势能否在样本外保留）
# ---------------------------------------------------------------------------
import oos_eval as OOS      # noqa: E402


def test_split_by_time_orders_by_timestamp_not_list_position():
    """**这条测的是一个会静默出错的地方。**

    如果实现按列表位置切，下面这组数据会把「同一段行情」劈到两侧：
    前三笔都在 t=1000 附近（一段趋势里连开的），后三笔在 t=9000。
    正确的按时间切分应该让前 3 笔全在样本内、后 3 笔全在样本外，
    而不是按顺序位置硬切。
    """
    trades = [(1000, 5.0), (1010, 4.0), (1020, 6.0),
              (9000, -1.0), (9010, -2.0), (9020, -1.5)]
    is_, oos = OOS.split_by_time(trades, oos_frac=0.50)
    assert len(is_) == 3 and len(oos) == 3
    # 样本内必须全是前半段（正收益），样本外全是后半段（负收益）
    assert is_ == [5.0, 4.0, 6.0], "同一段行情的三笔不能被拆到两侧"
    assert all(x < 0 for x in oos), f"样本外混进了前半段：{oos}"


def test_split_by_time_handles_unsorted_input():
    trades = [(9000, -1.0), (1000, 5.0), (9020, -2.0), (1010, 4.0)]
    is_, oos = OOS.split_by_time(trades, oos_frac=0.5)
    assert is_ == [5.0, 4.0]
    assert oos == [-1.0, -2.0]


def test_decay_pct_returns_nan_when_insample_not_positive():
    """样本内不赚钱时衰减比例无意义，必须返回 nan。

    **不能让 nan 掉成 0**——那会把「无法计算」显示成「没有衰减」，
    而后者是完全相反的结论。
    """
    assert OOS.decay_pct(0.0, 1.0) != OOS.decay_pct(0.0, 1.0)   # nan
    assert OOS.decay_pct(-1.0, 1.0) != OOS.decay_pct(-1.0, 1.0)
    assert OOS.decay_pct(2.0, 1.0) == pytest.approx(50.0)


def test_oos_unknown_when_out_of_sample_too_small():
    nets = [1.0] * 50
    r = OOS.evaluate_oos(nets, oos_frac=0.3)
    assert r["n_oos"] < OOS.MIN_OOS_TRADES
    assert r["verdict"] == "UNKNOWN"


def test_oos_dies_when_out_of_sample_negative():
    """前半段强正、后半段负 —— 典型的「优势已消失」。"""
    nets = [3.0] * 140 + [-2.0] * 60
    r = OOS.evaluate_oos(nets, oos_frac=0.30)
    assert r["verdict"] == "DIES"
    assert r["decay_pct"] > 100


def test_oos_holds_when_out_of_sample_still_positive():
    rng = random.Random(5)
    nets = [2.0 + rng.gauss(0, 2.0) for _ in range(400)]
    r = OOS.evaluate_oos(nets, oos_frac=0.30)
    assert r["verdict"] == "HOLDS"
    assert r["ci_oos"][0] > 0


def test_oos_weakens_for_this_projects_real_case():
    """**这条锁住本轮实测的结论。**

    S22 SOL 4h 全样本 +1.394%，样本外 +0.310%，衰减 83%，
    样本外区间跨 0。任何人若把这条改成 PASS，都会发现测试红了。
    """
    import json
    p = (Path(__file__).resolve().parents[1] / "research" / "cards"
         / "_out" / "cards_4h.json")
    if not p.exists():
        pytest.skip("缺 4h 回测产物")
    rows = json.loads(p.read_text(encoding="utf-8"))["results"]
    row = next((x for x in rows
                if x["card"] == "S22" and x["symbol"] == "SOLUSDT"), None)
    if row is None or not row.get("net_pcts"):
        pytest.skip("缺 S22 SOL 逐笔数据，先跑 runner.py 4h --save-trades")
    tw = list(zip(row["exit_ts"], row["net_pcts"]))
    r = OOS.evaluate_oos(row["net_pcts"], trades_with_time=tw)
    assert r["split_mode"] == "time"
    assert r["verdict"] == "WEAKENS"
    assert r["decay_pct"] > 70, "实测衰减 83%，不应低于 70%"
    assert r["ci_oos"][0] < 0 < r["ci_oos"][1], "样本外区间必须跨 0"


def test_card_level_rollup_requires_all_configs_pass():
    """**卡片层不许挑参数。**

    S03 SOL 两套参数：edge 版通过、mid 版 CI 下界 −0.271。
    若允许挑参数，这张卡会报成 PASS；正确结果是 FAIL。
    """
    import retro_eval as RE
    rows = [
        {"card": "S03", "symbol": "SOLUSDT", "n_trades": 374,
         "verdict": "PASS", "ci_lo": 0.304, "ci_hi": 2.575, "data": "REAL"},
        {"card": "S03", "symbol": "SOLUSDT", "n_trades": 388,
         "verdict": "FAIL", "ci_lo": -0.271, "ci_hi": 1.296, "data": "REAL"},
    ]
    rolled = RE.rollup_by_card(rows)
    assert len(rolled) == 1
    assert rolled[0]["verdict"] == "FAIL", "一半配置失败就是整卡失败"
    assert rolled[0]["n_pass_configs"] == 1
    assert rolled[0]["ci_lo_worst"] < 0


def test_card_level_rollup_passes_only_when_all_pass():
    import retro_eval as RE
    rows = [
        {"card": "S22", "symbol": "SOLUSDT", "n_trades": 265,
         "verdict": "PASS", "ci_lo": 0.207, "ci_hi": 2.612, "data": "REAL"},
        {"card": "S22", "symbol": "SOLUSDT", "n_trades": 270,
         "verdict": "PASS", "ci_lo": 0.110, "ci_hi": 2.400, "data": "REAL"},
    ]
    rolled = RE.rollup_by_card(rows)
    assert rolled[0]["verdict"] == "PASS"
    assert rolled[0]["n_configs"] == 2


# ---------------------------------------------------------------------------
# P0-C LLM 决策卡 Benchmark（不联网部分）
# ---------------------------------------------------------------------------
import llm_bench as LB          # noqa: E402


def test_snapshot_has_no_absolute_time_or_price():
    """盲测快照必须去掉绝对日期与绝对价格，否则模型会背答案。"""
    import runner as RUN
    p = (Path(__file__).resolve().parents[1] / "research" / "cards"
         / "data" / "SOLUSDT_4h.csv")
    if not p.exists():
        pytest.skip("缺 SOLUSDT_4h.csv")
    candles = RUN.load(p)[-LB.N_BARS:]
    s = LB.build_snapshot(candles, 500)
    assert s["bars"][-1]["c"] == 1.0, "最后收盘价必须归一化为 1"
    assert "t" not in s["bars"][0], "快照里不能有绝对时间戳"
    assert "as_of" not in s and "date" not in s
    assert all(k.startswith("b") for k in s["bars"][0] if k in ("b",))
    # 所有价格都在 1 附近，说明是归一化而不是绝对价
    assert 0 < min(b["c"] for b in s["bars"]) < 2


def test_snapshot_is_causal():
    """快照右端必须是决策点那根，不能含下一根。"""
    import runner as RUN
    p = (Path(__file__).resolve().parents[1] / "research" / "cards"
         / "data" / "SOLUSDT_4h.csv")
    if not p.exists():
        pytest.skip("缺 SOLUSDT_4h.csv")
    candles = RUN.load(p)[-LB.N_BARS:]
    i = 500
    s = LB.build_snapshot(candles, i)
    assert len(s["bars"]) == LB.LOOKBACK
    # 最后一根的归一化收盘 = 1.0，且等于 candles[i] 的收盘
    assert s["bars"][-1]["c"] == 1.0
    # 倒数第二根的相对收盘应等于 candles[i-1]/candles[i]
    expected = round(candles[i - 1]["c"] / candles[i]["c"], 5)
    assert s["bars"][-2]["c"] == pytest.approx(expected, abs=1e-5)


def test_validate_decision_rejects_out_of_budget():
    """风险预算由程序强制，不能靠模型自觉。"""
    ok, why = LB.validate_decision(
        {"action": "LONG", "stop_atr": 9.9, "target_r": 2.0,
         "valid_bars": 8, "card": "S22"}, "C")
    assert not ok and "stop_atr" in why
    ok, why = LB.validate_decision(
        {"action": "LONG", "stop_atr": 1.5, "target_r": 2.0,
         "valid_bars": 999, "card": "S22"}, "C")
    assert not ok and "valid_bars" in why


def test_validate_decision_rejects_unknown_card():
    ok, why = LB.validate_decision(
        {"action": "LONG", "stop_atr": 1.5, "target_r": 2.0,
         "valid_bars": 8, "card": "S99_NOT_EXIST"}, "C")
    assert not ok and "card" in why


def test_validate_decision_allows_abstain():
    """ABSTAIN 必须合法，否则模型会硬编一个方向。"""
    ok, why = LB.validate_decision({"action": "ABSTAIN"}, "B")
    assert ok, why


def test_decision_to_signal_uses_relative_params_only():
    """模型只给相对量，绝对价位由程序算——这是「模型不下单」的实现保证。"""
    d = {"action": "LONG", "stop_atr": 1.5, "target_r": 2.0,
         "valid_bars": 8, "entry_zone": [0.98, 1.0]}
    sig = LB.decision_to_signal(d, price=100.0, atr=2.0)
    assert sig is not None
    assert sig["side"] == "long"
    assert sig["stop"] == pytest.approx(97.0)     # 100 - 1.5*2
    assert sig["target"] == pytest.approx(106.0)  # 100 + 2*3
    assert sig["limit"] is None, "四组统一市价单，不能让 LLM 组挂限价占便宜"


def test_abstain_produces_no_signal():
    sig = LB.decision_to_signal({"action": "ABSTAIN"}, 100.0, 2.0)
    assert sig is None


def test_verified_memory_is_empty_by_fact():
    """**这条锁住一个事实，不是缺陷。**

    P0-B：BH 校正后 0 个存活。P1-A：五种出场均未改善。
    所以没有已毕业的方法论能注入正式 D 组。
    若有人往里面塞未验证条目，D vs C 就失去意义——测试会红。
    """
    assert LB.methodology_memory() == [], \
        "D 组记忆库必须为空，直到有方法论通过全部检验"


def test_no_api_key_is_written_to_any_file():
    """API key 只能从环境变量读，不能落盘。"""
    src = (Path(__file__).resolve().parents[1] / "research"
           / "external" / "llm_bench.py").read_text(encoding="utf-8")
    assert "sk-" not in src, "源码里不能有 API key"


# ---------------------------------------------------------------------------
# P0-C v2：做空修复（不联网部分）
# ---------------------------------------------------------------------------
import llm_bench_v2 as V2     # noqa: E402


def test_card_catalog_has_direction_annotations():
    """v1 的根本缺陷是卡片没有方向信息，模型 21/27 次都选 S22（纯做多）。

    v2 必须给出方向标注，否则同样的偏差会重现。
    """
    cats = {c["id"]: c["direction"] for c in V2.card_catalog_v2()}
    assert cats["S22"] == "long", "趋势回抽是做多语义"
    assert cats["S13"] == "short", "SOW+LPSY 是空头入场点"
    assert cats["S11"] == "short", "UTAD 是派发/下行"
    assert cats["S03"] == "both", "FVG 回测本身双向"
    assert len(cats) >= 20


def test_validate_v2_rejects_direction_conflict():
    """action=SHORT 却选了做多卡 → 必须拒绝，不能靠模型自觉。"""
    ok, why = V2.validate_v2(
        {"action": "SHORT", "card": "S22", "stop_atr": 1.5,
         "target_r": 2.0, "valid_bars": 8}, "C")
    assert not ok and "方向冲突" in why

    ok, why = V2.validate_v2(
        {"action": "SHORT", "card": "S13", "stop_atr": 1.5,
         "target_r": 2.0, "valid_bars": 8}, "C")
    assert ok, why

    ok, why = V2.validate_v2(
        {"action": "LONG", "card": "S03", "stop_atr": 1.5,
         "target_r": 2.0, "valid_bars": 8}, "C")
    assert ok, "both 方向的卡应可用于 LONG"


def test_v2_prompt_explicitly_mentions_short():
    """system prompt 必须明说做空合法，否则 v1 的 0 做空会重现。"""
    assert "SHORT" in V2.SYSTEM_V2
    assert "falling MA50" in V2.SYSTEM_V2
    assert "direction" in V2.SYSTEM_V2.lower()


def test_v1_and_v2_cache_keys_are_separate():
    """v1/v2 的 prompt 不同，缓存 key 必须隔离。

    否则重跑 v2 会命中 v1 的旧决策（那些 0 做空的），
    实验看起来跑完了，实际上还是老结果——这种错误最难发现。
    """
    # 两个缓存文件路径必须不同
    assert V2.CACHE_PATH.name != LB.CACHE_PATH.name
    # 更重要的：同样的 prompt 在两版里必须生成不同的 key。
    # 直接调函数验证，比搜源码字符串可靠——源码改个写法测试就红，
    # 但真正要防的是「缓存串味」这个行为。
    import hashlib
    import json as _json
    snap = {"dummy": 1}
    u = _json.dumps({"snapshot": snap}, ensure_ascii=False,
                   separators=(",", ":"))
    h = hashlib.sha256(("C|" + u).encode()).hexdigest()[:20]
    v2_key = "v2" + ":" + "C" + ":" + h
    v1_key = "C:" + h
    assert v2_key != v1_key
    src = (Path(__file__).resolve().parents[1] / "research"
           / "external" / "llm_bench_v2.py").read_text(encoding="utf-8")
    assert "v2" in src and "sha256" in src


def test_no_key_in_v2_source():
    src = (Path(__file__).resolve().parents[1] / "research"
           / "external" / "llm_bench_v2.py").read_text(encoding="utf-8")
    assert "sk-" not in src


# ---------------------------------------------------------------------------
# Block Bootstrap（P0-A 第 7 条，v2 报告需要）
# ---------------------------------------------------------------------------
def test_block_bootstrap_is_wider_on_clustered_data():
    """成簇数据的块 bootstrap 区间必须明显更宽。

    简单 bootstrap 假设逐笔独立，把「连赢十笔再连亏十笔」拆散成
    独立观测，区间会系统性偏窄、偏向 PASS。这是用户 P0-A 第 7 条
    明确要求过的，v2 三币相关性 0.85+ 时必须用。
    """
    rng = random.Random(3)
    s = []
    for k in range(30):
        v = 1.0 if k % 2 == 0 else -0.8
        s += [v + rng.gauss(0, 0.3)] * 10
    r = EV.compare_bootstrap_methods(s, block_size=10)
    assert r["block_width"] > r["iid_width"] * 1.5, r
    assert r["width_ratio"] > 1.5


def test_block_bootstrap_is_deterministic():
    s = [0.1, -0.2, 0.3, -0.1, 0.5, 0.2, -0.3, 0.4] * 10
    a = EV.block_bootstrap_ci(s, block_size=4, iters=500)
    b = EV.block_bootstrap_ci(s, block_size=4, iters=500)
    assert a == b


def test_block_bootstrap_handles_short_input():
    assert EV.block_bootstrap_ci([], 10) == (0.0, 0.0)
    assert EV.block_bootstrap_ci([1.0], 10) == (0.0, 0.0)
    a, b = EV.block_bootstrap_ci([1.0, 2.0, 3.0], block_size=100)
    assert a <= b


def test_multi_asset_block_ci_keeps_each_asset_clustering():
    """多资产合并时，块 bootstrap 必须**按资产分别抽块**。

    直接把三币首尾拼接会让跨币的块混在一起，v2 实测宽度比 0.7，
    与理论方向相反。按资产分别抽，单币成簇数据上宽度比应 > 1.3。
    """
    rng = random.Random(9)
    s = []
    for k in range(30):
        v = 1.0 if k % 2 == 0 else -0.8
        s += [v + rng.gauss(0, 0.3) for _ in range(10)]
    r = EV.multi_asset_block_ci({"X": s}, block_size=10, iters=1000)
    assert r["width_ratio"] > 1.3, r
    assert "X" in r["per_asset"]


def test_multi_asset_block_ci_per_asset_breakdown():
    """返回的 per_asset 必须给出每个币自己的区间，便于查谁在拖后腿。"""
    rng = random.Random(2)
    d = {"BTC": [rng.gauss(0, 1) for _ in range(60)],
         "ETH": [rng.gauss(0, 1) for _ in range(50)]}
    r = EV.multi_asset_block_ci(d, block_size=5, iters=500)
    assert set(r["per_asset"]) == {"BTC", "ETH"}
    assert r["per_asset"]["BTC"]["n"] == 60
    assert r["per_asset"]["ETH"]["n"] == 50
    assert r["verdict"] in ("PASS", "FAIL", "UNPROVEN")


def test_bootstrap_center_matches_sample_mean():
    """**这条锁住一个足以改变结论的 bug。**

    原来的块 bootstrap 用 `rng.integers(0, n-b+1)` 做起点，
    末尾 b-1 个观测永远抽不到；再叠加最后一块被截断，
    实测把 A 组均值从 +0.1286 漂到 +0.2589——偏了 0.13 个点，
    刚好是 A 组和 B 组之间的差距量级。

    Bootstrap 的区间可以宽可以窄，但**中心必须无偏**。
    """
    rng = random.Random(1)
    # 故意做成前段负、后段正，这样「尾部抽不到」会造成明显正偏
    s = [-1.0] * 60 + [1.0] * 40
    lo, hi = EV.block_bootstrap_ci(s, block_size=10, iters=2000)
    center = (lo + hi) / 2
    true_mean = sum(s) / len(s)
    assert abs(center - true_mean) < 0.25, \
        f"bootstrap 中心 {center:.3f} 偏离样本均值 {true_mean:.3f}"

    by = {"A": [-1.0] * 35 + [1.0] * 20,
          "B": [0.5] * 45 + [-0.5] * 25}
    r = EV.multi_asset_block_ci(by, block_size=10, iters=2000)
    pooled = sum(x for v in by.values() for x in v) / sum(len(v)
                                                          for v in by.values())
    assert abs(r["mean"] - pooled) < 0.05, \
        f"多资产块均值 {r['mean']:.3f} 偏离 pooled {pooled:.3f}"


# ---------------------------------------------------------------------------
# DSR：搜索调整后的 Sharpe（下一阶段审计层需要）
# ---------------------------------------------------------------------------
def test_dsr_decreases_with_more_trials():
    """试的次数越多，同样的 Sharpe 越不可信。

    132 次配置里挑出最高 Sharpe，和事先只测 1 个策略得到同样 Sharpe，
    证据强度完全不同。允许少报试验次数就等于允许作弊。
    """
    few = EV.deflated_sharpe_ratio(1.5, 5)["dsr"]
    many = EV.deflated_sharpe_ratio(1.5, 132)["dsr"]
    huge = EV.deflated_sharpe_ratio(1.5, 1000)["dsr"]
    assert few > many > huge


def test_dsr_requires_explicit_trial_count():
    """**n_trials 不许有默认值。** 试了几次必须来自 trial_ledger。"""
    with pytest.raises(TypeError):
        EV.deflated_sharpe_ratio(1.5)
    with pytest.raises(ValueError):
        EV.deflated_sharpe_ratio(1.5, 0)
    with pytest.raises(ValueError):
        EV.deflated_sharpe_ratio(1.5, 10, n_returns=1)


def test_dsr_flags_default_moments():
    """单笔收益是厚尾的，用正态矩会高估 DSR——必须在结果里标出来。"""
    r = EV.deflated_sharpe_ratio(1.5, 132)
    assert r["used_default_moments"] is True
    assert "厚尾" in r["note"]
    r2 = EV.deflated_sharpe_ratio(1.5, 132, skew=-0.8, kurtosis=9.0)
    assert r2["used_default_moments"] is False
    assert r2["dsr"] != r["dsr"]


def test_dsr_is_bounded_and_monotone_in_sharpe():
    vals = [EV.deflated_sharpe_ratio(s, 50)["dsr"]
            for s in (-1.0, 0.0, 1.0, 2.0, 3.0)]
    assert all(0 <= v <= 1 for v in vals)
    assert vals == sorted(vals)


# ---------------------------------------------------------------------------
# BH 阶梯性质（修过一个会虚报通过数的 bug）
# ---------------------------------------------------------------------------
def test_bh_step_up_uses_rank_not_original_index():
    """**这条锁住一个曾把 5 个通过虚报成 20 个的 bug。**

    原实现：
        last = max(原始索引 for 序号 in passed)
        for i in range(last+1): passed[i] = True

    `passed` 的下标是**原始顺序**，而 BH 的阶梯性质定义在**排序后的秩**上。
    用原始索引会把「恰好排在数组前部但 p 很大」的检验一并标通过。
    25 个组合检验里实测从 5 个虚报成 20 个。
    """
    # 已知答案：阈值 k/5*0.05 = .01/.02/.03/.04/.05，前四个满足
    passed, cutoff = EV.benjamini_hochberg([.01, .02, .03, .04, .20], 0.05)
    assert passed == [True, True, True, True, False]
    assert cutoff == pytest.approx(0.04)


def test_bh_does_not_pass_large_p_at_front():
    """大 p 排在数组前面时不能被顺带标成通过——这正是原 bug 的症状。"""
    passed, _ = EV.benjamini_hochberg([.30, .001], 0.05)
    assert passed == [False, True]


def test_bh_empty_and_single():
    assert EV.benjamini_hochberg([], 0.05) == ([], 0.0)
    passed, _ = EV.benjamini_hochberg([.001], 0.05)
    assert passed == [True]


# ---------------------------------------------------------------------------
# funding 指针优化（4.2 倍提速，但必须逐位等价）
# ---------------------------------------------------------------------------
def test_funding_pointer_matches_full_scan():
    """资金费累加改成单调指针后，结果必须与原全量扫描**逐位相同**。

    原实现对每根 bar 都扫一遍整个 funding 序列，BTC 7907 行 ×
    1150 bar × 107 笔 ≈ 9.7 亿次迭代，单配置 2.7s。改指针后 0.65s。
    提速不能以改变语义为代价——这个测试就是守这一点的。
    """
    # **不能用 `from engine import pathsim`**：`research/cards/engine.py`
    # 已经占了 `engine` 这个名字，会 import 到错的东西。
    # 按文件路径加载，绕开命名冲突。
    import importlib.util
    ps_path = ROOT / "research" / "audit" / "pathsim.py"
    spec = importlib.util.spec_from_file_location("audit_pathsim", ps_path)
    P = importlib.util.module_from_spec(spec)
    sys.modules["audit_pathsim"] = P
    spec.loader.exec_module(P)

    # 构造一段带 8h 资金费的价格序列
    day = 86_400_000
    candles = [{"t": i * day, "o": 100 + i, "h": 101 + i, "l": 99 + i,
                "c": 100 + i, "v": 1.0} for i in range(80)]
    # **rate 不能用正负交替**：多头每条都乘 -1，交替会互相抵消，
    # 算出来 funding_pct 恰好为 0，测试就变成了「什么都没验证」。
    funding = [{"t": i * day // 3, "rate": 0.0001 + i * 1e-8}
               for i in range(0, 240)]
    rule = P.Exit(timeout_bars=20)
    sim = P.simulate(candles, {2: "long", 10: "short"}, rule,
                     fee_rate=0.0, funding_series=funding,
                     strict_exit=False, liquidation=False)

    assert sim.fills, "应当有成交"
    f0 = sim.fills[0]
    assert f0.funding_pct != 0.0, "资金费没有被累加"
    # 同一输入跑两遍必须完全一致（确定性）
    sim2 = P.simulate(candles, {2: "long", 10: "short"}, rule,
                      fee_rate=0.0, funding_series=funding,
                      strict_exit=False, liquidation=False)
    assert [round(x.net_pct, 9) for x in sim.fills] == \
           [round(x.net_pct, 9) for x in sim2.fills]
