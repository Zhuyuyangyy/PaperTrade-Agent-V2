# A01 缓存覆盖与数据质量复扫

- 扫描时间：2026-12-01（UTC）
- 扫描脚本：`research/sprint9/agents/a01_quality_scan.py`
- 运行日志：`research/sprint9/_tmp/a01_quality_scan.log`
- 明细：`research/sprint9/_out/coverage_daily.json`、`research/sprint9/_out/coverage_minute.json`
- 口径：只读本地缓存；未联网、未下载、未插值、未填补缺口。ZIP 实际打开并读取 CSV，不只看文件名。

## 1. 结论摘要

| 项目 | 实测结果 |
|---|---:|
| 日线可交易 symbol（跨目录去重） | **1062** |
| 其中 universe 元数据中的可交易 symbol | **1057** |
| universe 元数据总 symbol | 1075 |
| universe 中的结算残留键（名字含 `SETTLED`） | 18 |
| 有真实日线缓存的退市 symbol | **119** |
| selection 选中的 symbol / 有日线缓存 | **170 / 170** |
| selection 中的退市 symbol | **45** |
| 日线价格/流量异常 | **7 个 symbol，各 1 行** |
| 日线 ZIP/CSV 读取或解析失败 | **0 文件 / 0 行** |
| 分钟线缓存 | **258 个日包，371,520 行** |
| 分钟线质量异常 | **0** |

universe 的 136 个退市记录中，17 个是 `SETTLED` 结算残留键；其余 **119 个可交易退市 symbol 均有真实日线缓存**。缓存的 1062 个可交易 symbol 比 universe 的 1057 个多 5 个：`哈基米USDT`、`币安人生USDT`、`我踏马来了USDT`、`牛来USDT`、`龙虾USDT`。这是两份本地清单的快照差异，不是本次联网核验结果。

## 2. 日线缓存实测

### 2.1 来源目录

| 来源目录 | ZIP | CSV | symbol 目录/记录 | 原始行数 | 时间戳去重行数 |
|---|---:|---:|---:|---:|---:|
| `_cache/daily` | 25,428 | 0 | 1080 目录，其中 1062 可交易、18 结算残留 | 755,179 | 755,179 |
| `_cache/xsec_daily` | 3,061 | 35 | 190 个可交易 symbol | 115,331 | 63,288 |
| `_cache/pit_monthly` | — | — | 1094 个 JSON 汇总文件 | 不适用 | 不适用 |

`xsec_daily` 的 190 个 symbol 全部也出现在 `daily`，不是额外的 190 个资产。`xsec_daily` 同时存在 ZIP、汇总 CSV，以及部分 symbol 的重复 ZIP 目录：

- CSV 与 ZIP 跨格式重叠：**50,783 行**。
- 42 个 symbol 的 ZIP 在同来源目录内重复缓存同一月份：**1,260 行**（每个 symbol 30 行）。
- 上述重复是缓存表示重复，不是 1,260 个独立行情异常；JSON 将两者分开计数。
- 若每个 symbol 优先采用 `daily`，可交易 symbol 的去重日线总行数为 **754,454**。

### 2.2 逐 symbol 覆盖字段

`coverage_daily.json` 的 `symbols[]` 按“来源目录 + symbol”保存：

- `source_directory`：真实来源目录。
- `months`：实际有行月份、每月行数、应有天数、缺失天数、具体日期。
- `missing_months_within_observed_span`：实际首月至末月之间没有数据的月份。
- `first_day` / `last_day`：实际数据首末日。
- `missing_days_within_observed_span` / `gap_runs`：实际首末日之间的缺失日与连续区间。
- `raw_rows` / `unique_rows`：原始行数与按时间戳去重后的行数。
- `duplicate_timestamp_rows_within_format` / `cross_format_overlap_rows`：同格式重复与跨格式重叠。
- `symbol_kind`：`trading_symbol` 或 `settlement_residual`。

缺口只统计“实际首末日之间”。未请求月份、未缓存日期、可能的网络失败均**没有**被解释为无成交。

### 2.3 内部日线缺口

- `daily` 中可交易 symbol：**54 个**存在实际首末日之间的缺口，共 **336 天**。
- selection 的 170 个 symbol：**16 个**存在缺口，共 **101 天**。
  - 15 个 symbol 均在 `2022-02-26` 至 `2022-02-28` 缺 3 天，并在 `2022-04-01` 至 `2022-04-02` 缺 2 天：FIL、GTC、HBAR、LIT、LTC、NEAR、OGN、RLC、RSR、SAND、SOL、TRX、XLM、XRP、ZEC（均 USDT）。
  - `ICPUSDT` 在 `2022-09-01` 至 `2022-09-26` 缺 26 天。
- 上述 selection 的 101 个缺失日全部在 2022 年，早于 H9-01/H9-02 的 2023-01 研究窗口；在该窗口内未观察到这些 symbol 的额外内部日线缺口。
- 结算残留键另有长缺口，已保留在 JSON，但不计入可交易资产摘要。

### 2.4 日线数据异常

所有扫描文件均可读，未发现 ZIP 损坏、CSV 解析失败、非正价格、`high < low`、high 低于 open/close、low 高于 open/close、负成交量或负 taker 量。

发现 **7 行 `taker_buy_volume > volume`**：

| symbol | 日期 | volume | taker_buy_volume |
|---|---|---:|---:|
| ARBUSDT | 2023-09-19 | 53,196,965.0 | 75,647,001.6 |
| COMBOUSDT | 2023-09-20 | 2,838,185.4 | 2,995,403.7 |
| DYDXUSDT | 2023-11-30 | 24,048,704.1 | 27,400,442.6 |
| EGLDUSDT | 2023-09-19 | 120,959.2 | 168,924.5 |
| GTCUSDT | 2023-11-30 | 6,493,961.6 | 11,031,042.8 |
| MAGICUSDT | 2023-11-30 | 14,921,409.4 | 17,139,937.7 |
| THETAUSDT | 2023-09-19 | 10,093,669.5 | 13,857,545.5 |

判定使用 `taker > volume * (1 + 1e-9) + 1e-12`。这些行不能被直接用于“主动买入量占总量”类指标；是否保留或剔除需由下游明确处理，本次未修改数据。

## 3. 分钟线缓存实测

### 3.1 日期覆盖与行数

| 市场 | symbol | 实际日期范围 | 日包数 | 行数 | 1440 行/日 |
|---|---|---|---:|---:|---:|
| 永续 1m | BTCUSDT | 2026-09-25 → 2026-11-29 | 66 | 95,040 | 66/66 |
| 永续 1m | ETHUSDT | 2026-09-25 → 2026-11-29 | 66 | 95,040 | 66/66 |
| 永续 1m | SOLUSDT | 2026-09-25 → 2026-11-29 | 66 | 95,040 | 66/66 |
| 现货 1m | BTCUSDT | 2026-10-31 → 2026-11-29 | 30 | 43,200 | 30/30 |
| 现货 1m | ETHUSDT | 2026-10-31 → 2026-11-29 | 30 | 43,200 | 30/30 |
| 现货 1m | SOLUSDT | 无缓存 | 0 | 0 | 不适用 |

永续请求窗口为 2026-09-01 → 2026-11-29，但本地只有 09-25 起的 66 天；09-01 → 09-24 共 24 天/币没有缓存。**缺失原因 UNVERIFIED**，不能判为无成交，也不能归因于网络失败。

### 3.2 质量检查

对全部 258 个日包、371,520 行逐行检查，结果均为 0：

- 重复时间戳：0
- 严格倒序相邻时间戳：0
- UTC 分钟网格偏移：0
- 文件名日期与时间戳日期不一致：0
- 价格 `<= 0`：0
- `high < low`：0
- high 低于 open/close：0
- low 高于 open/close：0
- 负成交量：0
- 负 taker 量：0
- `taker_buy_volume > volume`：0
- 已缓存日内的缺失分钟：0
- 文件读取失败：0

全部 371,520 行均解析到 `taker_buy_volume` 字段。毫秒/微秒按时间戳数值量级转换，缓存日期与反解 UTC 日期一致。

## 4. PIT 月度汇总

`_cache/pit_monthly` 有 **1094** 个 JSON，JSON 解析失败 0，空 `months` 记录 **14**。空记录 symbol：

`AMDLUSDT`、`ARTYUSDT`、`CCJUSDT`、`ETNUSDT`、`FRHCUSDT`、`HK1888USDT`、`HYPEUSDC`、`IBITUSDT`、`IGVUSDT`、`JNJUSDT`、`NIOUSDT`、`SOXXUSDT`、`TRXUSDC`、`XIAOMIUSDT`。

这些 JSON 是月度汇总元数据，不是原始 K 线。汇总值与原始 ZIP 的逐行一致性 **UNVERIFIED**；空汇总不能解释为无成交。

## 5. 下游可用性

| 下游用途 | 可用性 |
|---|---|
| H9-01 / H9-02 日线横截面与退市资产池 | **可用**。170/170 selected symbol 有缓存，含 45 个退市 symbol；必须按实际首末日和内部缺口建面板，不能补零或插值。 |
| 日线 taker/OFI 类指标 | **部分可用**。7 个 symbol 各 1 行 taker 量大于总量，需显式处理。 |
| H9-03 / H9-04 永续分钟信号 | **缓存区间内可用**。BTC/ETH/SOL 各 66 天、95,040 行，质量异常 0；09-01 → 09-24 不可用，原因 UNVERIFIED。 |
| H9-07 现货-永续领先滞后 | **BTC/ETH 缓存可用**。共同缓存 2026-10-31 → 2026-11-29，各 43,200 行；跨市场逐分钟对齐 **UNVERIFIED**；**SOL 现货无缓存**。 |
| H9-08 队列/盘口被动成交 | **UNVERIFIED**。本次扫描的 K 线缓存不包含盘口深度或委托队列。 |
| PIT 上市/退市与流动性排序 | **元数据可用但需复核**。1094 个 JSON 中 14 个空记录；退市标签沿用 universe 的月份规则，非交易所官方状态。 |

## 6. 明确未验证事项

- 未缓存日期在交易所是否存在成交：**UNVERIFIED**。
- 网络失败、归档延迟、交易所停牌分别造成了哪些缺失：**UNVERIFIED**。
- 缓存与交易所 API 的逐行一致性：**UNVERIFIED**。
- PIT 月度汇总与原始 ZIP 的逐行一致性：**UNVERIFIED**。
- 退市/上市状态的交易所官方确认：**UNVERIFIED**。
- 现货 SOL 分钟历史是否存在成交：**UNVERIFIED**；本地无缓存。
- BTC/ETH 现货与永续的逐分钟时间戳对齐：**UNVERIFIED**；本次仅分别检查单一市场内部质量。
