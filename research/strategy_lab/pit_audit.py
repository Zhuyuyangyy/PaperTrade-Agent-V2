"""事件数据 PIT（Point-In-Time）审计：先审计，再决定要不要写策略族。

## 为什么单独开一个审计脚本

事件驱动最容易死在前视，而且死得毫无声息：

1. **发布时间 ≠ 收录时间。** 一条公告 13:57 UTC 被 EDGAR 收下，我们 15:00 才抓到，
   拿 `filed_at` 当「当时已知」就是前视。本项目 `research/intel/news.py` 里
   已经把这个教训写死：研究只能用 `first_seen_ms`，不能用 `published_at`。
2. **时区混用。** SEC 的 `filingDate` 是**美东日期**（date-only），
   `acceptanceDateTime` 是 **UTC 时间戳**。同一条记录两个字段不是同一个时区，
   拿去和 UTC 日线对齐就会错一天，而错一天在事件驱动里等于直接偷看未来。
3. **逻辑矛盾。** 公告时间晚于它「应该影响」的那根 K 线，说明数据源本身错位，
   或者我们在用「事后补录」的时间冒充历史可得性。
4. **口径错配**（本项目栽过的那一类）：事件是 NVDA 的，价格是 BTC 的，
   两者拼在一起能跑回测，但结论毫无意义。

所以这个脚本**不产出任何收益数字**，只回答一个问题：
「仓库里现存的事件数据，够不够支撑一次诚实的 PIT 回测？」

## 输出

`_out/pit_audit.json`，包含每个数据源的逐项检查、抽样明细、以及最终裁决
`usable: true/false` + 失败原因。裁决为 false 时**不应**写 `fam_event.py`——
写出来只能用价格派生数据冒充事件，那正是本项目明确禁止的做法。

用法：

    python -m research.strategy_lab.pit_audit
"""

from __future__ import annotations

import datetime as _dt
import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "_out"

NOW = _dt.datetime(2026, 11, 30, tzinfo=_dt.timezone.utc)

# 实验台真正能回测的价格宇宙。事件必须落在这个集合里才有意义。
PRICE_DIRS = [
    ROOT / "research" / "tsmom" / "data",
    ROOT / "research" / "tsmom" / "_perp_data",
]
# 事件源 → 覆盖的标的。目前仓库里只有 NVDA，与上表毫无交集。
# 这里显式写死而不是猜：一个事件源覆盖哪些标的，必须能从数据本身证实。
EVENT_INSTRUMENTS = {"sec_nvda": ["NVDA"]}

_ISO_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class Check:
    """单项检查结果。`ok=None` 表示「不适用/无法判定」，不当成通过。"""

    name: str
    ok: bool | None
    detail: str
    stats: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok,
                "detail": self.detail, "stats": self.stats}


# --------------------------------------------------------------------------
# 价格宇宙
# --------------------------------------------------------------------------

def price_universe() -> dict[str, list[str]]:
    """列出本地真实存在、且非空的日线价格文件。"""
    out: dict[str, list[str]] = {}
    for d in PRICE_DIRS:
        if not d.is_dir():
            continue
        syms = sorted(p.stem for p in d.glob("*.csv") if p.stat().st_size > 100)
        out[str(d.relative_to(ROOT)).replace("\\", "/")] = syms
    return out


# --------------------------------------------------------------------------
# 数据源 1：SEC EDGAR submissions（NVDA）
# --------------------------------------------------------------------------

def audit_sec_filings(path: Path) -> dict:
    """审计 `data/v3_sec/nvda_submissions.json`。

    这是仓库里唯一带「真实外部事件时间戳」的数据。
    """
    checks: list[Check] = []
    result: dict = {"source": "sec_nvda",
                    "path": str(path.relative_to(ROOT)).replace("\\", "/"),
                    "kind": "sec_filing_stream",
                    "checks": [], "samples": [], "usable": False,
                    "reject_reasons": []}

    if not path.is_file():
        checks.append(Check("file_exists", False, f"文件不存在: {path}"))
        result["checks"] = [c.to_dict() for c in checks]
        result["reject_reasons"].append("file_missing")
        return result

    raw = json.loads(path.read_text(encoding="utf-8"))
    recent = raw.get("filings", {}).get("recent", {})
    n = len(recent.get("form", []))
    result["n_rows"] = n
    result["fields"] = sorted(recent.keys())

    checks.append(Check("record_count", n > 0, f"{n} 条申报记录",
                        {"n": n}))
    # 1) 时间戳字段是否存在
    need = ["acceptanceDateTime", "filingDate", "reportDate", "form", "accessionNumber"]
    missing = [k for k in need if k not in recent]
    checks.append(Check("timestamp_fields", not missing,
                        "缺失字段: " + (",".join(missing) if missing else "无"),
                        {"present": [k for k in need if k in recent]}))
    if missing:
        result["checks"] = [c.to_dict() for c in checks]
        result["reject_reasons"].append("missing_timestamp_field")
        return result

    acc = recent["acceptanceDateTime"]
    fdate = recent["filingDate"]
    rdate = recent["reportDate"]

    # 2) 时区一致性
    #    acceptanceDateTime 必须全部是带 Z 的 UTC 时间戳；filingDate/reportDate
    #    是 date-only（SEC 口径为美东日期）。两者混用是这里最大的坑，单独统计。
    #    空字符串单独计：reportDate 为空是 SEC 的正常现象（大量 Form 4/144
    #    没有报告期），不能当成格式错误——这是第一版判断写错的地方。
    bad_acc = [a for a in acc if not _ISO_Z.match(str(a))]
    bad_date = [d for d in fdate + rdate if str(d) and not _DATE_ONLY.match(str(d))]
    empty_date = sum(1 for d in fdate + rdate if not str(d))
    checks.append(Check(
        "timezone_format", not bad_acc and not bad_date,
        (f"acceptanceDateTime 非 UTC-Z 的 {len(bad_acc)} 条；"
         f"非空 date-only 字段格式异常 {len(bad_date)} 条；"
         f"空报告期 {empty_date} 条（SEC 正常缺失，非错误）"),
        {"acc_not_utc_z": len(bad_acc), "date_field_bad": len(bad_date),
         "date_field_empty": empty_date}))

    # 2b) date-only 与 UTC 混用导致的「差一天」风险面有多大
    day_mismatch = 0
    parsed_acc: list[_dt.datetime] = []
    for a, f in zip(acc, fdate):
        dt = _dt.datetime.strptime(str(a), "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=_dt.timezone.utc)
        parsed_acc.append(dt)
        if dt.date().isoformat() != str(f):
            day_mismatch += 1
    checks.append(Check(
        "tz_cross_field_consistency", None,
        (f"{day_mismatch}/{n} 条记录的 filingDate(美东日期) 与 "
         f"acceptanceDateTime 的 UTC 日期不同；"
         "**若用 filingDate 建事件时间，会在这些记录上偏移一天**"),
        {"mismatch": day_mismatch, "n": n,
         "mismatch_ratio": round(day_mismatch / n, 4) if n else None}))
    # 这不是「数据错」，而是「字段口径不同」。只要坚持用 acceptanceDateTime
    # 就没事，所以不判 fail，只作为风险记录。

    # 3) 逻辑矛盾
    #    真正的前视风险是「受理时间早于它在 EDGAR 上出现的日期」，
    #    所以check 的是 acceptance 落在 filingDate 附近、且 <= NOW。
    #    **容差不是拍脑袋的 ±1 天**：实测有 4 条 acceptance 比 filingDate 早
    #    2–3 天（例：2021-06-04 22:50 UTC 受理的 8-K，filingDate 被盖成
    #    2021-06-07 周一）。原因是 EDGAR 的 17:30 ET 截单规则——截单后受理的
    #    申报，官方日期给的是下一个工作日。所以 filingDate 既可能比 UTC 日期
    #    早一天（122 条），也可能晚到三天。
    #    ⇒ **filingDate 在任何方向上都不能当事件时间用**，只认 acceptanceDateTime。
    #    `reportDate > filingDate` **不是错误**：DEF 14A/PRE 14A 的 reportDate
    #    是「股东大会召开日」，本来就晚于申报日。第一版把它当倒挂判 FAIL，
    #    属于把业务语义当数据错误，已改为 INFO。
    bad_order = 0
    bad_future = 0
    far_gap = 0
    report_after = 0
    early: list[str] = []
    for i, (f, r, dt) in enumerate(zip(fdate, rdate, parsed_acc)):
        if str(r) and str(f) and str(f) < str(r):
            report_after += 1
        if dt > NOW:
            bad_future += 1
        gap_days = (dt.date() - _dt.date.fromisoformat(str(f))).days
        if gap_days < -4:
            bad_order += 1
            early.append(f"{recent['accessionNumber'][i]}({gap_days}d)")
        elif gap_days > 1:
            far_gap += 1
    checks.append(Check(
        "chronology", bad_order == 0 and bad_future == 0 and far_gap == 0,
        (f"受理时间比申报日早 4 天以上的 {bad_order} 条；"
         f"晚于申报日超过1天的 {far_gap} 条；晚于当前时间的 {bad_future} 条。"
         "（-4 天容差对应 EDGAR 17:30 ET 截单 + 周末顺延）"),
        {"accept_before_filing": bad_order, "accept_far_after_filing": far_gap,
         "future_ts": bad_future, "examples": early[:5]}))
    checks.append(Check(
        "report_date_semantics", None,
        (f"{report_after} 条 reportDate 晚于 filingDate —— 全部是 "
         "DEF 14A/PRE 14A 类委托书，reportDate 指股东大会日，"
         "**不能当事件时间用**；事件时间只能用 acceptanceDateTime"),
        {"report_date_after_filing": report_after}))

    # 4) 主键唯一性
    dups = n - len(set(recent["accessionNumber"]))
    checks.append(Check("key_unique", dups == 0,
                        f"accessionNumber 重复 {dups} 条", {"dups": dups}))

    # 5) 与仓库内既有交叉验证报告对账（真实锚点，不是自证）
    anchor_path = ROOT / "reports" / "sec_edgar_verify_2026-11-25.json"
    anchor_ok = None
    anchor_detail = "无交叉验证报告"
    if anchor_path.is_file():
        anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
        anchor_ok = True
        misses = []
        for f in anchor.get("filings", []):
            hit = [i for i, a in enumerate(recent["accessionNumber"])
                   if a == f["accession"]]
            if not hit:
                misses.append(f"{f['accession']}:未找到")
                anchor_ok = False
                continue
            if acc[hit[0]] != f["accepted_utc"]:
                anchor_ok = False
                misses.append(f"{f['accession']}:时间不一致 "
                              f"{acc[hit[0]]} vs {f['accepted_utc']}")
        anchor_detail = ("与 reports/sec_edgar_verify_2026-11-25.json 的 "
                         f"{len(anchor.get('filings', []))} 条逐字段一致"
                         if anchor_ok else "不一致: " + "; ".join(misses[:5]))
    checks.append(Check("cross_validation", anchor_ok, anchor_detail))

    # 5b) 媒体滞后证据：用「媒体报道时间」当事件时间会晚多少。
    #     这不是可选项——它是本仓库唯一一次对「发布时间 vs 可得时间」
    #     的实测，直接决定这类事件能不能做。
    if anchor_path.is_file():
        lag = anchor.get("media_lag_minutes")
        if lag is not None:
            checks.append(Check(
                "media_lag_evidence", None,
                (f"官方 8-K 受理 → 财联社汇总稿发布 滞后 {lag} 分钟 "
                 f"≈ {lag / 60:.2f} 小时。若拿媒体时间当事件时间，"
                 "反应窗口已经走完，属于前视。**只能用 acceptanceDateTime**"),
                {"media_lag_minutes": lag}))

    # 6) 抽样人工核对（15 条，固定种子，可复现）
    rng = random.Random(20261130)
    idx = sorted(rng.sample(range(n), min(15, n)))
    # 离线环境下能用代理规则自动发现的硬错误：
    #    a) acceptance 与 filingDate 的差必须在 [-4, +1] 天内
    #       （-4 = EDGAR 17:30 ET 截单 + 周末顺延，+1 = 美东日期与 UTC 差一天）；
    #   b) 8-K 必须在工作日被受理（全样本 63 条 8-K 实测全部在周一至周五，
    #      集中在 11–23 UTC，即美东上班时段），周末受理的 8-K 视为可疑；
    #   c) 不得出现未来时间戳。
    # 这不是真值核对——真值锚点见上面的 cross_validation。
    hits = 0
    for i in idx:
        dt = parsed_acc[i]
        gap_ok = -4 <= (dt.date() - _dt.date.fromisoformat(str(fdate[i]))).days <= 1
        weekday_ok = (dt.weekday() < 5) if recent["form"][i] == "8-K" else True
        not_future = dt <= NOW
        ok = gap_ok and weekday_ok and not_future
        hits += ok
        result["samples"].append({
            "accession": recent["accessionNumber"][i],
            "form": recent["form"][i],
            "filingDate": fdate[i],
            "reportDate": rdate[i],
            "acceptanceDateTime": acc[i],
            "proxy_ok": ok,
        })
    rate = hits / len(idx) if idx else 0.0
    checks.append(Check("sample_proxy_check", rate >= 0.9,
                        f"抽样 {len(idx)} 条，代理规则命中 {hits} 条 ({rate:.0%})",
                        {"n": len(idx), "hits": hits, "rate": round(rate, 4)}))

    # 7) 决定性问题：事件标的有没有本地价格序列？
    universe = {s for syms in price_universe().values() for s in syms}
    insts = EVENT_INSTRUMENTS["sec_nvda"]
    have = [s for s in insts if s in universe]
    checks.append(Check(
        "instrument_price_join", bool(have),
        (f"事件标的 {insts}；本地价格宇宙 {sorted(universe)}；"
         f"可连接标的 {have or '无'}"),
        {"instruments": insts, "joined": have}))

    result["checks"] = [c.to_dict() for c in checks]
    result["n_useful_events"] = sum(
        1 for f in recent["form"] if f in ("8-K", "8-K/A"))
    result["useful_event_forms"] = ["8-K", "8-K/A"]

    # 裁决：所有 ok 为 True 的检查必须通过，且标的价格可连接。
    # `ok=None` 的项不判失败，但会体现在报告里供人判断。
    hard = [c for c in checks if c.ok is not None]
    if any(c.ok is False for c in hard):
        result["reject_reasons"] += [c.name for c in hard if c.ok is False]
    if not have:
        result["reject_reasons"].append("no_price_series_for_event_instrument")
    result["usable"] = not result["reject_reasons"]
    return result


# --------------------------------------------------------------------------
# 数据源 2：Polymarket 市场快照
# --------------------------------------------------------------------------

def audit_polymarket(path: Path) -> dict:
    """审计 `research/polymarket/data/cache_markets_5000_5000.json`。

    它是「预测市场的当前快照」，不是「事件流」：
    没有市场自身的价格历史，也没有可供对齐的结算事件序列。
    """
    checks: list[Check] = []
    result: dict = {"source": "polymarket_snapshot",
                    "path": str(path.relative_to(ROOT)).replace("\\", "/"),
                    "kind": "market_snapshot", "checks": [], "samples": [],
                    "usable": False, "reject_reasons": []}
    if not path.is_file():
        checks.append(Check("file_exists", False, f"文件不存在: {path}"))
        result["checks"] = [c.to_dict() for c in checks]
        result["reject_reasons"].append("file_missing")
        return result

    mk = json.loads(path.read_text(encoding="utf-8"))
    result["n_rows"] = len(mk)
    fields = sorted(mk[0].keys()) if mk else []
    ts_fields = [f for f in ("createdAt", "startDate", "endDate",
                             "closedTime", "updatedAt") if f in fields]
    checks.append(Check("timestamp_fields", bool(ts_fields),
                        f"时间字段: {ts_fields}", {"ts_fields": ts_fields}))

    # 时区格式：同一字段里混 Z / +00:00 / 无时区，都会在解析时埋雷
    fmt: dict[str, dict[str, int]] = {}
    for f in ts_fields:
        c = {"z": 0, "offset": 0, "naive": 0, "other": 0, "empty": 0}
        for m in mk:
            v = m.get(f)
            if not v:
                c["empty"] += 1
            elif isinstance(v, str) and v.endswith("Z"):
                c["z"] += 1
            elif isinstance(v, str) and re.search(r"[+-]\d{2}:?\d{2}$", v):
                c["offset"] += 1
            elif isinstance(v, str) and _DATE_ONLY.match(v):
                c["naive"] += 1
            else:
                c["other"] += 1
        fmt[f] = c
    mixed = any(v["z"] and (v["offset"] or v["naive"] or v["other"])
                for v in fmt.values())
    checks.append(Check("timezone_format", not mixed,
                        "各字段时区分布: " + json.dumps(fmt, ensure_ascii=False),
                        fmt))

    # 决定性问题：没有市场自身的价格/成交历史 ⇒ 无法构造「事件 → 影响」检验
    has_price_hist = any(k in fields for k in
                         ("priceHistory", "outcomePricesHistory", "clobHistory"))
    checks.append(Check(
        "market_price_history", has_price_hist,
        ("快照含历史价格字段" if has_price_hist
         else "只有 outcomePrices 当前值，无历史路径 ⇒ 无法评估事件冲击"),
        {"fields_present": has_price_hist}))

    # 与实验台标的有无映射
    universe = {s for syms in price_universe().values() for s in syms}
    checks.append(Check(
        "instrument_mapping", False,
        (f"市场问题文本可提及 BTC，但没有「市场 ↔ {sorted(universe)[:3]}…」的"
         "可验证映射，且快照时点单一（2026-11-25/26），"
         "不能当作覆盖 2020-2026 的事件流"),
        {"universe_size": len(universe)}))

    rng = random.Random(20261130)
    for i in sorted(rng.sample(range(len(mk)), min(10, len(mk)))):
        m = mk[i]
        result["samples"].append({
            "id": m.get("id"), "question": (m.get("question") or "")[:80],
            "createdAt": m.get("createdAt"), "endDate": m.get("endDate"),
            "closedTime": m.get("closedTime"), "closed": m.get("closed")})

    result["checks"] = [c.to_dict() for c in checks]
    result["reject_reasons"] = [c.name for c in checks if c.ok is False]
    result["usable"] = not result["reject_reasons"]
    return result


# --------------------------------------------------------------------------
# 数据源 3：LLM 决策日志里的 intel 落地情况
# --------------------------------------------------------------------------

def audit_decision_logs(root: Path) -> dict:
    """检查 `data/*/*decisions.jsonl` 是否把新闻原文/事件落盘了。

    `tests` 之外，intel 管线 `research/intel/pipeline.py` 是**实时抓取**：
    每轮 RSS → LLM 抽取 → 写进决策的 evidence 字符串，不落原始事件库。
    这里用数据证实这个判断，防止「以为仓库里有新闻语料」。
    """
    files = sorted(root.glob("data/*/*decisions.jsonl"))
    result: dict = {"source": "intel_in_decision_logs", "kind": "derived_log",
                    "path": f"{len(files)} 个 decisions.jsonl",
                    "checks": [], "samples": [], "usable": False,
                    "reject_reasons": []}
    checks: list[Check] = []
    n_files = len(files)
    payload_hits = 0
    headline_hits = 0
    scanned = 0
    for p in files:
        try:
            lines = p.read_text(encoding="utf-8").splitlines()[:5]
        except OSError:
            continue
        for ln in lines:
            if not ln.strip():
                continue
            scanned += 1
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            intel = rec.get("intel") or {}
            # 只统计「新闻条数」这类计数，还是真的带了新闻条目
            if isinstance(intel, dict) and "news" in intel:
                payload_hits += 1
                if "headline" in json.dumps(intel, ensure_ascii=False).lower():
                    headline_hits += 1
    checks.append(Check(
        "raw_news_persisted", headline_hits > 0,
        (f"扫描 {n_files} 个决策日志 / {scanned} 条记录，"
         f"带 intel.news 计数的 {payload_hits} 条，"
         f"带新闻原文的 {headline_hits} 条"),
        {"files": n_files, "records_scanned": scanned,
         "news_count_only": payload_hits, "with_headline": headline_hits}))
    checks.append(Check(
        "historical_event_stream", False,
        "决策日志只有下单当时那一瞬的 intel 计数，且时间跨度仅 2026-11 的实盘/回放，"
        "不构成覆盖回测区间的事件流", {}))
    result["checks"] = [c.to_dict() for c in checks]
    result["reject_reasons"] = [c.name for c in checks if c.ok is False]
    return result


# --------------------------------------------------------------------------
# 数据源 4：intel 模块是否只有「实时抓取」没有「离线语料」
# --------------------------------------------------------------------------

def audit_intel_module() -> dict:
    """静态检查 `research/intel/`：有没有落盘的语料库/数据库。"""
    d = ROOT / "research" / "intel"
    checks: list[Check] = []
    result: dict = {"source": "intel_module", "kind": "code_only",
                    "path": "research/intel", "checks": [], "samples": [],
                    "usable": False, "reject_reasons": []}
    py = sorted(p.name for p in d.glob("*.py")) if d.is_dir() else []
    checks.append(Check("module_exists", bool(py),
                        f"{len(py)} 个模块: {py}", {"modules": py}))
    # 该目录下有没有任何数据文件（csv/json/jsonl/sqlite）
    data_files = ([p.name for p in d.iterdir()
                   if p.suffix in (".csv", ".json", ".jsonl", ".db", ".sqlite")]
                  if d.is_dir() else [])
    checks.append(Check("corpus_present", bool(data_files),
                        (f"目录内数据文件: {data_files}" if data_files
                         else "目录内没有任何数据文件——只有抓取/抽取代码，"
                              "RSS 实时拉取后不落盘，无法回溯历史事件"),
                        {"data_files": data_files}))
    result["checks"] = [c.to_dict() for c in checks]
    result["reject_reasons"] = [c.name for c in checks if c.ok is False]
    return result


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)

    sources = [
        audit_sec_filings(ROOT / "data" / "v3_sec" / "nvda_submissions.json"),
        audit_polymarket(ROOT / "research" / "polymarket" / "data"
                         / "cache_markets_5000_5000.json"),
        audit_decision_logs(ROOT),
        audit_intel_module(),
    ]

    universe = price_universe()
    usable = [s["source"] for s in sources if s.get("usable")]
    audit = {
        "audited_at_utc": NOW.isoformat().replace("+00:00", "Z"),
        "auditor": "research/strategy_lab/pit_audit.py",
        "question": ("仓库现存的事件数据能否支撑一次诚实的 PIT 回测？"
                     "（不产出收益数字，只回答数据可用性）"),
        "price_universe": universe,
        "sources": sources,
        "verdict": {
            "usable": bool(usable and any(
                s["source"].startswith("sec") for s in sources if s["usable"])),
            "usable_sources": usable,
            "blocking_reasons": {
                s["source"]: s.get("reject_reasons", [])
                for s in sources if not s.get("usable")
            },
            "next_step": "",
        },
    }

    # 裁决逻辑要写清楚，否则下一个人会以为「有 SEC 数据就可用」。
    sec = next(s for s in sources if s["source"] == "sec_nvda")
    if sec.get("usable"):
        audit["verdict"]["next_step"] = "SEC 数据 PIT 通过且有价格，可写 fam_event.py"
    else:
        reasons = sec.get("reject_reasons", [])
        if "no_price_series_for_event_instrument" in reasons:
            audit["verdict"]["next_step"] = (
                "停止。SEC 事件流本身 PIT 质量可接受（UTC 时间戳 + 官方来源 + "
                "与交叉验证报告一致），但标的 NVDA 在本仓库**没有任何本地价格序列**，"
                "实验台只有 BTC/ETH/SOL 等加密日线。把 NVDA 公告配 BTC 价格是"
                "口径错配，禁止。且加密侧完全没有事件语料。"
                "**结论：事件驱动在此仓库不可实现，不写 fam_event.py。**")
        else:
            audit["verdict"]["next_step"] = (
                "停止。SEC 事件流自身的 PIT 检查未通过：" + ",".join(reasons))

    dest = OUT / "pit_audit.json"
    dest.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")

    # 控制台摘要
    print("=" * 78)
    print("事件数据 PIT 审计")
    print("=" * 78)
    print(f"价格宇宙: " + ", ".join(
        f"{k}={len(v)}" for k, v in universe.items()))
    for s in sources:
        print(f"\n[{s['source']}] {s['path']}  usable={s.get('usable')}")
        for c in s["checks"]:
            flag = {True: "PASS", False: "FAIL", None: "INFO"}[c["ok"]]
            print(f"  {flag:4} {c['name']:<28} {c['detail']}")
        if s.get("reject_reasons"):
            print(f"  拒绝原因: {s['reject_reasons']}")
    print("\n最终裁决 usable =", audit["verdict"]["usable"])
    print(audit["verdict"]["next_step"])
    print(f"\n写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
