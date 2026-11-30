# TSMOM strict 口径全量重跑

日期：2026-11-30
范围：300 个配置（10 币 × 30 组合）+ 306 次试验登记
引擎：`engine_sha=sha256:75ac4c28…`（退出延后一根 + 强平）
数据：`data_hash=sha256:…`

---

## 结论

**退出前视修掉后，TSMOM 的表现系统性变差：69.7% 的配置净期望下降，均值 −0.069 个百分点。**

但正期望配置数只从 211 掉到 209——说明**多数配置本来就在 0 附近**，
前视带来的那点虚高刚好把一批边缘配置推过了零线。

搜索调整后（DSR，n_trials=306），**没有任何配置能称为证据**：
最佳配置年化 Sharpe 仅 0.367，而纯噪音在 306 次试验下的期望最大 Sharpe 是 2.917。

---

## 1. 修了什么

| # | 缺陷 | 修法 | 影响 |
|---|---|---|---|
| 1 | 退出信号按当根收盘成交（前视） | 改为下一根开盘；无下一根则这笔不做 | 系统性下调 |
| 2 | 空头亏损无上界 | `adverse >= 1.0` 时截断为 −100% | 单笔最差从 −392.6% → −100.1% |
| 3 | `venue="futures"` 但数据是现货 | 声明改为 `spot` + `venue_note` | 仅声明，不改数字 |

**三处都在 `research/audit/pathsim.py`（真源），产物由 builder 重建。**

### 强平生效的硬证据

| | 旧口径 | 新口径 |
|---|---|---|
| 单笔最差 | **−392.6%** | **−100.08%** |
| 触发配置数 | 7 | **8** |

全部落在 DOGEUSDT——正是 `fair_control.py` 注释里提到的那个 −334%/笔的来源。
现在被截到 −100.08%，触发配置从 7 个变成 8 个（延后一根放大了逆向幅度）。
证据见 `_out/liquidation_evidence.json`。

---

## 2. 新旧对照

| 指标 | 数值 |
|---|---|
| 可比配置 | 300 |
| 净期望变化 均值 | **−0.0688** 个百分点 |
| 净期望变化 中位 | **−0.0709** |
| 变负配置 | **209/300（69.7%）** |
| 正期望配置 | 旧 211 → **新 209** |

### 按变体分解

| 变体 | n | 均值变化 | 变负 |
|---|---|---|---|
| regime | 50 | **−0.1162** | 46/50 |
| tsmom_short | 50 | **−0.1696** | 46/50 |
| tsmom | 50 | −0.0461 | 42/50 |
| riskadj | 100 | −0.0405 | 53/100 |
| tsmom_long | 50 | **+0.0005** | 22/50 |

**空头受损最重（−0.17）**。原因不是强平（强平对空头是改善），
而是**退出延后一根**——加密市场上涨时的下一根开盘通常更差，
空头回补被推迟一根的代价最高。

**纯多头几乎不变（+0.0005）**，因为它的退出大多发生在动量翻转后
价格已经回落，下一根开盘与当根收盘差异不大。

### 变化最大的配置

| 配置 | 旧 | 新 | 变化 |
|---|---|---|---|
| BNBUSDT__riskadj__90__thr2.0 | +49.313 | +10.370 | **−38.943** |
| BNBUSDT__riskadj__60__thr2.0 | +30.685 | +10.369 | −20.316 |
| XRPUSDT__riskadj__90__thr2.0 | +15.106 | −0.792 | −15.898 |
| DOGEUSDT__riskadj__90__thr2.0 | +4.559 | +65.947 | **+61.388** |
| DOGEUSDT__riskadj__60__thr2.0 | +0.995 | +16.091 | +15.097 |

改善最大和恶化最大的都在 `riskadj`——这个变体用 t 值阈值决定仓位，
对退出时点最敏感，所以延后一根对它的影响是双向放大。

---

## 3. DSR：搜索调整后没有幸存者

| 配置 | 均值 | 笔数 | 年化 SR | DSR |
|---|---|---|---|---|
| DOGEUSDT__tsmom_long__90 | +96.131% | 53 | 0.367 | 0.0068 |
| DOGEUSDT__riskadj__90__thr1.0 | +65.947% | 62 | 0.352 | 0.0064 |
| DOGEUSDT__tsmom__90 | +47.846% | 105 | 0.361 | 0.0066 |
| DOGEUSDT__tsmom_long__60 | +39.724% | 60 | 0.423 | **0.0084** |

- `n_trials = 306`，**来自 trial ledger 真实登记，不是手填**
- 纯噪音在 306 次试验下的期望最大 Sharpe：**2.917**
- 实测最佳 Sharpe：**0.367**——只有噪音上限的 1/8

**这不是「差一点显著」，是差一个量级。**

注意前四名里有三个是 DOGEUSDT。结合 P0-B 的发现（币种影响远大于策略），
这更像是**单币在特定区间的行情**，而不是策略优势。

---

## 4. 过程中修掉的四个 bug

这轮并行开发暴露的问题，都记下来。

### ① 改错了源文件

`skill/strategy-falsifier/agensi/scripts/verify.py` 是**产物**，
真源是 `research/audit/pathsim.py`（由 `build_agensi.py` 合并
`research/verify/*` 与 `research/audit/pathsim.py` 生成）。

我先改了产物，重建后修复被静默覆盖——`grep strict_exit` 从 5 变 0。
**这个错误最危险的地方是：重跑用的产物和最终提交的产物不一致，
而两次都「成功」了。**

修法：把改动移植到 `research/audit/pathsim.py`，重建，逐字节校验
产物与 LF 归一化后的内容一致。

### ② `xi` 未定义

移植时漏了 `xi = k` 的初始化，legacy 分支直接
`UnboundLocalError`。测试 `test_page_field_access_matches_engine_schema`
抓到了。修法：循环开头 `xi = k`，strict 分支覆盖为 `k+1`。

### ③ `--limit` 覆盖全量结果

`strict_rerun.py --limit 3` 把 300 条全量结果冲成 3 条，
而 ledger 仍显示 306 次试验——数据对不上。

修法：`--limit` 时写到 `scan_results_strict_smoke.json`，不碰全量文件。

### ④ 试验登记不幂等

同一 trial_id 重跑会重复 `register`，ledger 从 612 行涨到 1219 行。
读取侧按 id 聚合所以结论没错，但**文件本身看不出试了几次**，
而试验次数正是 DSR 的分母。

修法：`register` 幂等（同 id 直接返回）+ 新增 `compact()` 压掉重复行，
原始文件保留为 `.raw` 备审计。压缩后 1219 → 613 行（1 预算 + 306×2）。

### ⑤ 旧测试锁住了带前视的数字

`test_single_file_matches_inrepo_engine` 断言 `sum_pct == 61.06`，
strict 口径下是 `61.0826`。`test_replay_engine_compat_is_trade_identical`
用默认参数比对新引擎与旧回放模式。

修法：前者更新期望值并注明原因；后者显式传
`strict_exit=False, liquidation=False`，**并新增
`test_replay_strict_mode_matches_new_engine` 守住新口径**。
只跑旧口径等价测试会让人误以为修复已落地。

---

## 5. 仍然没修的三项

按 GAPS_AUDIT 的六项清单，这轮完成 3 项，剩 3 项：

| # | 缺口 | 状态 |
|---|---|---|
| 1 | 退出成交时点 | ✅ 已修 |
| 2 | 强平逻辑 | ✅ 已修 |
| 3 | 现货/永续语义 | ✅ 已修（声明层面） |
| 4 | 资金费计入 | ⚠️ **主扫描仍 `funding=False`** |
| 5 | 组合层检验 | ❌ 未做 |
| 6 | 随机对照分布对齐 | ❌ 未做（对照组已同步新口径） |

### 为什么资金费还是 False

改成现货口径后，`funding=False` 是**正确**的——现货没有资金费。
但这意味着：**如果要回答「计入资金费后 TSMOM 还剩多少」，
必须换永续 K 线重做一遍**，那是另一个实验，不是改个开关。

REPORT.md 里那个「资金费年化约 11.4%」仍是单独测算，
不能和主扫描结果混在一起读。

### 为什么组合层和对照分布没做

两项都是**分析层**工作，不改执行语义。它们应该在执行口径稳定后
一次做完，而不是边改引擎边改分析。这轮先锁住口径。

---

## 6. 产物与复现

| 文件 | 内容 |
|---|---|
| `research/audit/pathsim.py` | 真源：strict_exit + liquidation |
| `skill/strategy-falsifier/agensi/scripts/verify.py` | 产物（builder 生成） |
| `docs/falsifier/engine.py` | 网页副本（同步） |
| `research/tsmom/run.py` | `venue="spot"` + `venue_note` |
| `research/tsmom/strict_rerun.py` | 重跑驱动（含基线备份门禁） |
| `research/tsmom/strict_compare.py` | 新旧对照 + DSR |
| `research/tsmom/_out/scan_results_strict.json` | 300 条新结果 |
| `research/tsmom/_out_baseline/` | 357 个旧引擎 JSON（重跑前备份） |
| `reports/trial_ledger.jsonl` | 306 次试验（613 行） |
| `reports/trial_ledger.jsonl.raw` | 压缩前原始日志（1219 行） |

复现：

```bash
python research/tsmom/strict_rerun.py     # 300 配置，约 4 分钟
python research/tsmom/strict_compare.py   # 新旧对照 + DSR
```

**基线备份门禁**：`strict_rerun.py` 开跑前检查 `_out_baseline/` 是否有
≥300 个 JSON，没有就拒绝跑。因为 `run_engine` 会按 spec 名覆盖
`_out/*.json`，没有备份就跑等于就地销毁旧口径证据。

---

## 7. 这批结果意味着什么

TSMOM 的结论**没有翻转，只是更确定了**：

- 修前：211/300 配置正期望
- 修后：209/300 配置正期望
- 但 DSR 显示最好的那个也只有 0.0068

也就是说：**这批配置的正期望不是「修掉前视后消失了」，
而是「本来就在零附近，前视让它们看起来稍微更好一点」。**

真正的问题不是前视——是这个策略族在这批数据上没有可辨识的边际收益。
前视只是让这个事实晚了两轮才被发现。

下一步按优先级：
1. 组合层检验（10 币等权组合的净值/夏普，回答「分散能不能救」）
2. 随机对照分布对齐（现在只对齐中心，尾部没对齐）
3. 换永续 K 线做资金费口径（独立实验）
