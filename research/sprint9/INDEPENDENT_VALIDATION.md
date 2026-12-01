# Sprint 9 独立验证入口

完整报告：`research/sprint9/agents/A14_independent_validation.md`  
机器结果：`research/sprint9/_out/independent_validation.json`

## 总结论

**0 个候选通过 G0–G8。100U 模拟盘保持 HOLD。**

| 假设 | 判定 | 首个失败/阻塞点 |
|---|---|---|
| H9-01 流动性分层横截面 | FAIL（35 币子集）；全宇宙 INSUFFICIENT | G2/G5 |
| H9-02 幸存者偏差强断言 | FAIL（仅全池等权诊断） | 预注册阈值 |
| H9-03 OFI | FAIL | G2/G3 |
| H9-04 分钟级反转 | FAIL | G3 |
| H9-05 动态 Carry | FAIL | G4 |
| H9-06 残差动量 | FAIL / 未检出 | G2/G5 |
| H9-07 现货-永续领先 | FAIL（1m）；亚分钟 BLOCKED | G2 |
| H9-08 流动性溢价 | BLOCKED | G0：缺 L2/队列/逐笔 |
| H9-09 期限基差 | 数据试点 PASS；策略 BLOCKED | 缺完整历史与成本/保证金 |
| H9-10 统计套利 | FAIL | G2：协整不稳定 |
| H9-11 跨交易所 | FAIL | G3：成本吞没 |

## 关键边界

1. 所有 2020–2026 数据均已被研究过，**G6 全部 BLOCKED**；重新切分不等于独立样本外。
2. A07 的单币正 CI 与 `resid_*` 正 CI 全部撤回采信；最终只依据组合层 block CI 0/54、BH 0。
3. A04 的 k=0 只能证明 1m 分辨率下未分辨出 ≥1 根领先，不能证明真实领先为 0 秒。
4. 动态 carry 的“备用金获取 rf”公平口径仍为负超额，FAIL 不翻转。
5. 任何候选进入模拟盘前必须冻结规则，并使用未来数据做前瞻验证。
