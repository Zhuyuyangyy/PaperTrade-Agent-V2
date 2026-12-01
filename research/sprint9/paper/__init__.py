"""Sprint 9 模拟盘（paper trading）框架。

设计前提，先写在最前面，因为它决定了这个包该长什么样：

**本轮研究大概率没有策略能上线。** Sprint 8 九条路八条归零、唯一正超额的双腿
carry 也已衰减到低于无风险利率（见 `research/PROJECT_CONCLUSION.md`）。
所以这个包的第一目标是**框架正确性**，不是跑出收益。

判断「框架正确」的标准只有一条：**它不会凭空产出收益。**

具体拆成七条可检验的性质：

1. 100U 初始金，**不许追加、不许重置**（`Account.reset` 直接抛异常）
2. 策略只能看到 `bars[:i+1]`，结构上看不到未来
3. 费率 4bp、滑点、最小下单量、tick 精度全部显式建模
4. 达不到最小量就**拒单并记录原因**，不许四舍五入成一次假成交
5. 现金不足就拒单，不许透支
6. 数据异常（缺 bar / 价格不合法）→ 不交易、记录、维持原状
7. 全程空仓的基准策略终值必须**恰好** 100.00

第 7 条是整套框架的自检：只要任何一环偷偷扣了钱、加了钱、或者把没成交的
单子记成成交，`always_flat` 就不可能停在 100.00。

模块分工：

    account.py   账户状态与不变式（现金 / 持仓 / 保证金 / 权益）
    broker.py    撮合与约束（费率 / 滑点 / 最小量 / tick / 拒单）
    strategy.py  策略接口 + 三个对照策略
    runner.py    回放循环 + 全量事件记录 + 数据质量闸
    report.py    资金曲线 / 回撤 / 暴露 / 归因
    gates.py     G0–G8 上线闸门检查器
"""

from .account import Account, Position
from .broker import Broker, Fill, Reject, VenueSpec, BINANCE_SPOT_BTCUSDT
from .strategy import Strategy, AlwaysLong, AlwaysFlat, RandomEntry
from .runner import Bar, Runner, RunResult, check_bars
from .report import build_report

__all__ = [
    "Account", "Position",
    "Broker", "Fill", "Reject", "VenueSpec", "BINANCE_SPOT_BTCUSDT",
    "Strategy", "AlwaysLong", "AlwaysFlat", "RandomEntry",
    "Bar", "Runner", "RunResult", "check_bars",
    "build_report",
]
