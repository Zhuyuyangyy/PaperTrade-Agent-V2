# TSMOM 执行语义核查报告

日期：2026-11-30
初版：**只读核查**，未改代码、未重跑。
更新（同日）：第 1/2/3 项已修并全量重跑，见 `STRICT_RERUN.md`；
第 4/5 项已完成，见 `ANALYSIS_ROUND2.md`。
依据：逐文件读取代码，证据给出路径 + 行号。

---

## 结论先行

外部建议点名的六个缺口，逐条核查结果：

| # | 缺口 | 判定 | 是否需要重跑主结果 |
|---|---|---|---|
| 1 | 退出成交时点 | **已修正：退出改下一根开盘** | ✅ 已完成 300 配置全量重跑 |
| 2 | 强平逻辑 | **已修正：adverse>=1 截断 -100%** | ✅ 已完成 |
| 3 | 现货/永续语义 | **已修正：采用现货口径**（原「缺失且声明错误」） | 否（仅改声明，不改数字） |
| 4 | 资金费计入 | **已测**：永续 3.1 年窗 A/B，−0.075%/笔 | ✅ 见 `ANALYSIS_ROUND2.md` |
| 5 | 组合层检验 | **已做**：10/25 过 BH，但 beta 检验证否 | ✅ 见 `ANALYSIS_ROUND2.md` |
| 6 | 随机对照 | **已修**：持仓期分布对齐 + 禁止重叠，+2.81 CI[+0.74,+4.71] | ✅ 见 `../cards/CARDS_BETA_AUDIT.md` |

**最重要的发现：退出信号在 bar k 收盘确认，却按 bar k 的收盘价成交。**
`strict` 修复只存在于回放器，从未回灌主扫描与对照组。

---

## 1. 退出成交时点：确认存在前视

证据：`skill/strategy-falsifier/agensi/scripts/verify.py:332-335`

```python
elif rule.exit_signals and k in rule.exit_signals:
    # A signal exit is confirmed on the close, so anything that already
    # fired inside the bar wins; this is the last check for a reason.
    reason, price = rule.exit_signals[k], bar["c"]   # ← 同根收盘成交
```

**入场是对的**：同文件 `:229`、`:245` 用 i+1 开盘价。

**修复已经存在，但只在回放器里**：`research/tsmom/replay.py:125-131`

```python
if mode == "engine_compat":
    xi, exit_price = exit_i, candles[exit_i]["c"]      # 复现旧行为
else:
    xi = exit_i + 1
    if xi >= len(candles):
        continue
    exit_price = candles[xi]["o"]                      # strict：延后一根
```

`research/tsmom/verify_replay.py:56-64` 做了 2×2 等价性验证，
`REPORT.md:277-279` 记录单配置影响约 0.08 个百分点——
**数字不大，但方向是系统性高估**，且 300+ 个配置从未用 strict 重测。

主结果路径 `scan.py:80-87`、`fair_control.py:95-100` 都经过
`build_spec → run_engine`，也就是仍然带前视。

**对照组也带同一前视**：`verify.py:1010-1015` 调用同一个 `simulate`，
所以「策略 vs 随机入场」的比较虽然两边都错，但不是「同等条件」——
退出规则不同，前视的影响也不同。

---

## 2. 强平逻辑：主路径缺失

- 引擎没有保证金/强平截断：`verify.py:339-345`
  空头 `gross = 1 - price/entry`，价格翻倍时 gross 可低于 −100%。
- 回放器有开关但默认关闭：`replay.py:90` `liquidation=False`，
  `:141-144` 才有 adverse≥1 截断为 −1。
- 2×2 消融明确不启用：`ablation_2x2.py:19`。

对照组出现 −334%/笔（`fair_control.py:5-9` 注释），
就是缺失强平的直接后果。复利口径不具完整可交易性。

---

## 3. 现货/永续语义：已修正（采用现货口径）

**修正状态：已修正。** 原判定为「缺失且声明错误」，现已将 spec 统一为现货口径。

| 数据 | 来源 | 证据 |
|---|---|---|
| 日线 K 线 | **现货** | `fetch_daily.py:9`、`:30` |
| 资金费 | **永续**（单独测算，不进主扫描） | `fetch_funding.py:17`、`:25-28` |
| spec 声明 | **已改为 `venue="spot"`** | `run.py:132`（原为 `futures`） |

**修正内容**（仅 `run.py`）：
- `venue` 由 `"futures"` 改为 `"spot"`（`run.py:132`）。
- 新增 `venue_note` 字段，明确写入「现货口径 + `funding=False` 是刻意设定而非漏配 +
  永续资金费约 11.4% 为单独测算、不属主扫描口径」，让报告读者不会误以为忘了开资金费。
- `funding` 保持 `False`——现货本来就没有资金费，这是正确的口径，不是缺口。

**为什么选现货口径，而不是换成永续 K 线：**
1. 主数据实际就是现货日线（`fetch_daily.py` 的 `api.binance.com/api/v3/klines`，
   约 8~10 个主流币、8 年样本）。换成永续 K 线需重拉全部数据并全量重跑，
   代价大且会改变现有全部数字。
2. 资金费是**另外单独测算**的：`REPORT.md:219-226` 的「资金费年化约 11.4%」
   不属于主扫描口径；引擎也明确禁止现货开资金费（`verify.py:769-770`）。
3. 原声明 `venue="futures"` + `funding=False` 只是名义错误，不影响任何计算
   （`funding=False` 时 `venue` 不参与损益）。改声明即可消除误导，无需改数字。

`fetch_daily.py` 的 docstring 已明确「币安现货 K 线」（`:9`、`:30`），无误导性表述，
本次未作修改。

**是否需要重跑：否。** 本次只改 spec 声明与说明字段，未改价格、信号或任何计算，
`funding=False` 下 `venue` 不参与损益，旧结果数字不受影响。

---

## 4. 资金费计入：主扫描写死 False

- 引擎具备能力：`verify.py:260-273`、`:344-345`
- TSMOM spec 写死 `"funding": False`：`run.py:140`（第 3 条已确认为现货口径下的正确设定）
- 主扫描 `scan.py:80-87`、对照组 `fair_control.py:95-100` 全部不计资金费
- 只有回放器与 2×2 计入：`replay.py:74-85`、`:215-216`，`ablation_2x2.py:76`

`REPORT.md:219-226` 那个「资金费年化约 11.4%」是**单独测算**，
不是主扫描口径。等价性验证的门 3（`verify_replay.py:64`）也只校验手续费，
不含资金费。

---

## 5. 组合层检验：缺失

- `ablation_2x2.py:99-104`、`fair_control.py:106-118`：逐币逐回看独立跑
- `analyze.py:94-108`：只做描述统计，没有等权组合净值 / 夏普

`REPORT.md:287-288` 自认缺失。

---

## 6. 随机入场对照：部分实现，且对照组带同一前视

- 引擎有对照组：`verify.py:989-1015`、`:3912-3921`，`run.py:138` 启用 n=300
- 对齐方式：中位持仓 + 分腿（`fair_control.py:89-101`、`:106-118`）
- **只对齐中心，没对齐分布尾部**：均匀入场 + 固定超时 vs 动量翻转，
  见 `fair_control.py:21-25`、`REPORT.md:285-286`
- 对照 book 调用同一个带前视的 `simulate`（`verify.py:1010-1015`）

---

## 前视问题汇总

| 类型 | 位置 | 判定 |
|---|---|---|
| 退出用当根收盘成交 | `verify.py:332-335` | **确认前视** |
| 对照组用同一 simulate | `verify.py:1010-1015` | **确认前视** |
| 末端未平仓按最后收盘结算 | `signals.py:146-147` | 窗口末端结算，不算用未来数据算信号 |
| 信号生成本身 | `signals.py:66-67`、`:85-93`、`:106-115` | 无前视，只用 ≤i 数据 |
| 入场 | `verify.py:229`、`:245` | 无前视，i+1 开盘 |

**结论：问题集中在退出执行时点，不是信号生成。**

---

## 下一 Wave 的建议顺序

1. **先改 `verify.py:332-335`**：退出改成 `exit_i + 1` 开盘成交。
   这是所有结果的基础，不改它，后面全是白算。
2. **同步改对照组** `verify.py:1010-1015`，否则比较仍失真。
3. **强平**：把 `replay.py:141-144` 的截断逻辑上移到主引擎。
4. **现货/永续：已修正（见第 3 条）**——采用现货口径，spec 改为 `venue="spot"`，
   `funding` 保持 `False` 并新增 `venue_note` 说明理由。原「混合声明」问题已消除。
5. **资金费**：主扫描打开 `funding=True`，并把资金费纳入对照。
6. **全量重跑** 300+48 配置，用 strict 口径替换旧结果。
7. 最后再加组合层分析与分布对齐的随机对照。

**本轮没有做 1–7 的任何一项。** 修执行语义需要独立边界，
且必须同时重跑全部结果，不能只改代码不改数字。
