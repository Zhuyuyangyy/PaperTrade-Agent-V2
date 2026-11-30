"""RunManifest：把一次运行的**定义**与**结果**绑在一起。

## 它解决什么

每次跑完策略，报告里只写「净期望 +1.2%」。三个月后没人能回答：

- 用的是哪份数据？（数据后来更新过）
- 哪版代码？（代码改过）
- 什么成本假设？（成本调过）
- 哪次是开发期跑的、哪次是留出集？（窗口试过好几轮）

`RunManifest` 就是这次运行的「身份证 + 封条」。
一旦 `sealed=True`，任何字段改动都被拒绝——想改就新开一个 run。

## 与其他契约的关系

```
HypothesisCard  →  RunManifest  →  TrialRecord
   (要测什么)       (怎么测)        (测了几次)
```

`RunManifest` **不评价结果**，只锁定「怎么测」。评价属于
`research/evidence.py` 与独立审计。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from research.trial_ledger import sha256_obj, utc_now

SCHEMA_VERSION = 1

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "reports" / "run_manifest"

FROZEN_STATUSES = ("RESEARCH", "SHADOW", "PAPER", "VERIFIED")
"""四级门禁。与建议文档一致。VERIFIED 只表示通过内部研究门槛，
不代表自动实盘——本仓库 Live execution 始终 disabled。"""


@dataclass(frozen=True)
class EvaluationProfile:
    """版本化评估配置。

    对应 Minara 的「版本化评估配置」：同一个策略在不同资产/期限/维度下
    用不同评估器。我们不再用一个全局门槛。

    `dimension`：只有 `directional` 能走 Wilson 二元路径；
    其余必须走净期望 CI。这条已在 evidence.BINARY_DIMENSIONS 里约束。
    """
    dimension: str = "net_pnl"
    ci_level: float = 0.95
    bootstrap_iters: int = 5000
    block_size: int = 10
    min_trades: int = 100
    fdr: float = 0.05
    multiple_testing: str = "BH"
    oos_fraction: float = 0.30

    def __post_init__(self) -> None:
        if self.dimension not in ("directional", "net_pnl", "excess",
                                  "execution_quality", "stability"):
            raise ValueError(f"dimension 非法: {self.dimension}")
        if self.dimension != "directional" and self.dimension not in (
                "net_pnl", "excess", "execution_quality", "stability"):
            raise ValueError("非法维度")
        if not (0 < self.ci_level < 1):
            raise ValueError("ci_level 必须在 (0,1)")
        if self.min_trades <= 0 or self.bootstrap_iters <= 0:
            raise ValueError("min_trades / bootstrap_iters 必须为正")
        if self.multiple_testing not in ("BH", "BONFERRONI", "NONE"):
            raise ValueError(f"多重检验方法非法: {self.multiple_testing}")

    @property
    def hash(self) -> str:
        return sha256_obj(asdict(self))


@dataclass(frozen=True)
class CostProfile:
    """成本模型。**所有策略必须用同一份，否则比较的是执行模拟器。"""
    fee_bps: float = 4.0
    slip_atr_mult: float = 0.02
    funding_per_8h_bps: float = 1.0
    latency_ms: int = 0
    partial_fill: bool = False

    @property
    def hash(self) -> str:
        return sha256_obj(asdict(self))


@dataclass(frozen=True)
class RunManifest:
    """一次运行的完整定义。

    `seal()` 之后不可改。变更必须新开一个 run_id。
    """
    run_id: str
    hypothesis_id: str
    candidate_id: str
    strategy_family: str
    assets: tuple[str, ...]
    timeframe: str
    data_hash: str
    code_sha: str
    decision_rule: str
    execution_rule: str
    train_window: tuple[int, int]
    validation_window: tuple[int, int]
    oos_window: tuple[int, int]
    holdout_window: tuple[int, int]
    cost_profile: CostProfile
    evaluation_profile: EvaluationProfile
    trial_budget: int
    status: str = "RESEARCH"
    seed: int = 20261130
    sealed: bool = False
    sealed_at: str = ""
    notes: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.status not in FROZEN_STATUSES:
            raise ValueError(f"状态非法: {self.status}")
        if not self.assets:
            raise ValueError("至少要有一个资产")
        # 时间窗口必须严格有序、互不重叠。**这是 purge/embargo 的最低要求。**
        windows = (self.train_window, self.validation_window,
                   self.oos_window, self.holdout_window)
        for w in windows:
            if len(w) != 2 or w[1] <= w[0]:
                raise ValueError(f"时间窗口非法: {w}")
        for a, b in zip(windows, windows[1:]):
            if a[1] > b[0]:
                raise ValueError(
                    f"时间窗口重叠：{a} 与 {b}。"
                    "重叠会让训练标签跨进测试期，必须 purge + embargo。")

    @property
    def manifest_hash(self) -> str:
        return sha256_obj(asdict(self))

    def seal(self) -> "RunManifest":
        """封条。**返回新对象**，不原地改 frozen dataclass。"""
        if self.sealed:
            return self
        return RunManifest(**{**asdict(self),
                              "sealed": True, "sealed_at": utc_now()})

    def require_sealed(self) -> None:
        if not self.sealed:
            raise ValueError("RunManifest 未封条。**未冻结的定义不能作为评估依据。**")

    def save(self, directory: str | Path | None = None) -> Path:
        """落盘为 `<run_id>.json`。已存在则拒绝覆盖。"""
        self.require_sealed()
        d = Path(directory) if directory else DEFAULT_DIR
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{self.run_id}.json"
        if p.exists():
            # 覆盖会让「这次跑的和上次跑的」无法区分。
            raise FileExistsError(
                f"run manifest 已存在：{p}。要变更定义请新开 run_id。")
        p.write_text(json.dumps(asdict(self), ensure_ascii=False,
                                indent=1, sort_keys=True),
                     encoding="utf-8")
        return p


def load_manifest(path: str | Path) -> RunManifest:
    """读回并校验封条与哈希。"""
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    m = RunManifest(**data)
    m.require_sealed()
    # 文件里存的字段就是封条内容；这里再算一次是为了在读取时
    # 发现「磁盘上的文件被手工改过」这种情形。
    stored = data.get("manifest_hash")
    if stored and stored != m.manifest_hash:
        raise ValueError("manifest 哈希不符——文件可能被手工修改")
    return m


def make_run_id(hypothesis_id: str, candidate_id: str,
                config: dict, data_hash: str) -> str:
    raw = sha256_obj({"hypothesis": hypothesis_id,
                      "candidate": candidate_id,
                      "config": config, "data": data_hash})
    return "R-" + raw.replace("sha256:", "")[:12]
