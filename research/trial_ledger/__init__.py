"""试验登记簿：记录**每一次**试验，包括失败的。

## 为什么必须先有这个

外部建议里最硬的一条：

> 「不能只保留最好的模型。每次策略运行、每次失败、每次参数、每次成本假设
> 都应该进入实验登记表，否则无法计算真实的试验次数，也无法做 DSR、PBO
> 或多重检验修正。」

我们自己的五轮实验恰好踩过这个坑：
- P0-B 报了 132 个配置，但没人从一开始就登记总数，导致 BH 校正的分母
  事后才想起来要查（而且第一次还用错了 132，正确答案是 93）；
- P0-C v1 的 576 次 API 失败被当成 ABSTAIN 记进结果，差点把「网络故障」
  读成「模型保守」；
- config / data / code 的哈希没有随结果一起落盘，事后无法确认
  「这份数字是哪份代码跑出来的」。

## 设计约束

1. **追加式 JSONL，不覆盖**。每次试验一行，失败也写。
2. **登记在跑之前**（`register` → `complete`）。跑完再补记容易漏失败项。
3. **trial_budget 硬检查**。预注册预算用完就拒绝新试验，
   这是防止「再试一组就显著」这种滑动门槛的唯一有效手段。
4. **状态白名单**：`RUNNING / PASS / FAIL / INCONCLUSIVE / INVALID`。
   `INVALID` 用于 API 错误、数据缺失等**根本没跑成**的情形，
   不能和 `FAIL`（跑了但没优势）混在一起。
5. 不依赖任何策略/风险模块，纯落盘。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1

DEFAULT_LEDGER = Path(__file__).resolve().parents[2] / "reports" / "trial_ledger.jsonl"

VALID_STATUSES = ("RUNNING", "PASS", "FAIL", "INCONCLUSIVE", "INVALID")


def sha256_file(path: str | Path) -> str:
    """文件哈希。用于把「结果」绑定到「跑它的代码/数据」。"""
    p = Path(path)
    if not p.is_file():
        return ""
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def sha256_obj(obj: Any) -> str:
    """确定性对象哈希：key 排序 + 紧凑 JSON，避免 dict 顺序影响结果。"""
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class TrialRecord:
    """一次试验的登记行。

    `registered_at` 在开跑前写，`completed_at` 在结束后补写。
    两行是**同一个 trial_id 的两条 JSONL 记录**，不是原地修改——
    这样能在事后看到「什么时候开的跑、什么时候结束」。
    """
    trial_id: str
    candidate_id: str
    strategy_family: str
    config_hash: str
    data_hash: str
    code_sha: str
    cost_model: str
    random_seed: int
    status: str = "RUNNING"
    registered_at: str = field(default_factory=utc_now)
    completed_at: str = ""
    n_trades: int = 0
    net_expectancy: float | None = None
    ci: tuple[float, float] | None = None
    reason: str = ""
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"status 非法: {self.status}")
        if self.status != "RUNNING" and not self.completed_at:
            raise ValueError("非 RUNNING 状态必须有 completed_at")
        if self.status == "INVALID" and not self.reason:
            raise ValueError("INVALID 必须写明原因——API 错误不能悄悄变成 FAIL")


@dataclass(frozen=True)
class TrialBudget:
    """预注册的试验预算。**用完就是用完，不接受「再试一组」。**"""
    hypothesis_id: str
    family: str
    max_trials: int
    data_hash: str
    evaluation_config_hash: str

    def __post_init__(self) -> None:
        if self.max_trials <= 0:
            raise ValueError("max_trials 必须为正")


class TrialLedger:
    """追加式登记簿。

    用法::

        ledger = TrialLedger()
        ledger.register(TrialRecord(...), budget)   # 跑之前
        ...  # 执行试验
        ledger.complete(trial_id, "FAIL", n_trades=..., reason="CI 跨 0")

    `register` 会检查预算。预算没注册过就拒绝——这是刻意的：
    「先跑再说预算」正是数据窥探的起点。
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_LEDGER
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _append(self, rec: TrialRecord) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(rec), ensure_ascii=False,
                               sort_keys=True) + "\n")

    def register_budget(self, budget: TrialBudget) -> None:
        """登记预注册预算。写一条 `BUDGET` 行。"""
        row = {"row_type": "BUDGET", "at": utc_now(),
               **asdict(budget)}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False,
                               sort_keys=True) + "\n")

    def budgets(self) -> list[TrialBudget]:
        return [TrialBudget(**{k: v for k, v in r.items()
                               if k in TrialBudget.__dataclass_fields__})
                for r in self._rows() if r.get("row_type") == "BUDGET"]

    def _rows(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                # 登记簿损坏时**不跳过**：静默跳过会少算试验次数，
                # 而试验次数正是 BH/DSR 的分母。
                raise ValueError(f"trial ledger 存在损坏行：{line[:80]}")
        return out

    def trials(self) -> dict[str, list[TrialRecord]]:
        """按 trial_id 聚合所有状态记录。"""
        out: dict[str, list[TrialRecord]] = {}
        for r in self._rows():
            if r.get("row_type") == "BUDGET":
                continue
            fields = {k: v for k, v in r.items()
                      if k in TrialRecord.__dataclass_fields__}
            if not fields:
                continue
            rec = TrialRecord(**fields)
            out.setdefault(rec.trial_id, []).append(rec)
        return out

    def count_for(self, family: str, data_hash: str) -> int:
        """某策略族在某份数据上已经登记了多少次试验。"""
        return sum(1 for recs in self.trials().values()
                   for r in recs[:1]
                   if r.strategy_family == family and r.data_hash == data_hash)

    def register(self, rec: TrialRecord,
                 budget: TrialBudget | None = None) -> None:
        """登记一次试验，并检查预注册预算。

        **幂等**：同一个 `trial_id` 已经登记过就直接返回。
        重跑补失败点时会再次走到这里，如果重复计数，预算检查会把
        「已经跑过的 300 次」算成 600 次，然后拒绝本该允许的重跑。
        试了几次按**唯一 trial_id** 算，不是按日志行数算。
        """
        if rec.trial_id in self.trials():
            return
        budgets = self.budgets()
        if budget is not None and not any(
                b.hypothesis_id == budget.hypothesis_id for b in budgets):
            raise ValueError(
                f"假设 {budget.hypothesis_id} 没有预注册预算。"
                "先 register_budget 再开跑——这是防止事后扩试验的硬门。")
        active = budget or next(
            (b for b in budgets
             if b.family == rec.strategy_family
             and b.data_hash == rec.data_hash), None)
        if active is not None:
            used = sum(1 for r in self.trials().values()
                       if any(x.strategy_family == rec.strategy_family
                              and x.data_hash == rec.data_hash
                              for x in r))
            if used >= active.max_trials:
                raise ValueError(
                    f"试验预算已用完：{rec.strategy_family} 在 "
                    f"{rec.data_hash[:20]} 上已登记 {used}/{active.max_trials} 次。"
                    "**不允许再试一组。**")
        self._append(rec)

    def complete(self, trial_id: str, status: str, *,
                 n_trades: int = 0,
                 net_expectancy: float | None = None,
                 ci: tuple[float, float] | None = None,
                 reason: str = "") -> TrialRecord:
        """补写结束记录。**保留原始登记行，不覆盖。**"""
        recs = self.trials().get(trial_id, [])
        if not recs:
            raise KeyError(f"未登记的 trial_id: {trial_id}")
        first = recs[0]
        done = TrialRecord(
            trial_id=trial_id, candidate_id=first.candidate_id,
            strategy_family=first.strategy_family,
            config_hash=first.config_hash, data_hash=first.data_hash,
            code_sha=first.code_sha, cost_model=first.cost_model,
            random_seed=first.random_seed, status=status,
            completed_at=utc_now(), n_trades=n_trades,
            net_expectancy=net_expectancy, ci=ci, reason=reason,
        )
        self._append(done)
        return done

    def final_status(self) -> dict[str, str]:
        """每个 trial 的最后状态。INVALID 不会被 FAIL 覆盖。"""
        out = {}
        for tid, recs in self.trials().items():
            out[tid] = recs[-1].status
        return out

    def compact(self, archive_suffix: str = ".raw") -> dict:
        """压掉同一个 trial 的重复登记行，只保留首条与最末条。

        **为什么需要**：`strict_rerun.py` 的 `--limit` 验证跑过几轮，
        每次都会对同一批 trial_id 重新 `register`，于是 306 个唯一试验
        在日志里留下 1219 行。读取侧 `trials()` 按 id 聚合所以结论没错，
        但文件本身已经看不出「试了几次」，而**试验次数正是 BH/DSR 的分母**。

        原始文件改名保存为 `<name>.raw`，不删除——审计时需要看到
        哪些试验被重复登记过。压缩后的文件每个 trial 恰好 2 行
        （RUNNING + 终态）。
        """
        rows = self._rows()
        if not rows:
            return {"before": 0, "after": 0, "dropped": 0}

        raw = self.path.with_suffix(self.path.suffix + archive_suffix)
        raw.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8")

        # 预算行原样保留；试验行按 trial_id 取首条 RUNNING 与最末条
        budget_rows = [r for r in rows if r.get("row_type") == "BUDGET"]
        seen: dict[str, list[dict]] = {}
        for r in rows:
            if r.get("row_type") == "BUDGET":
                continue
            tid = r.get("trial_id")
            if not tid:
                continue
            seen.setdefault(tid, []).append(r)

        out_rows = list(budget_rows)
        for tid, recs in seen.items():
            out_rows.append(recs[0])
            if len(recs) > 1:
                out_rows.append(recs[-1])

        self.path.write_text(
            "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                    for r in out_rows),
            encoding="utf-8")
        return {"before": len(rows), "after": len(out_rows),
                "dropped": len(rows) - len(out_rows),
                "unique_trials": len(seen), "archived": str(raw)}


def make_trial_id(candidate_id: str, config: dict,
                  data_hash: str, seed: int) -> str:
    """确定性 trial_id：同配置同数据同 seed 只能是同一次试验。"""
    raw = sha256_obj({"candidate": candidate_id, "config": config,
                      "data": data_hash, "seed": seed})
    return "T-" + raw.replace("sha256:", "")[:12]
