# 第二阶段历史资料

面试请直接阅读[旅行 Agent 自进化面试稿](../../docs/phase2/final-results.md)。本页保留当时的题库、实验与审核依据，结果不跨批次相加。候选配置及测试需要按固定路径读取的证据仍保留在原目录。

[封存实验和上游代码](rsi-experiments.md) · [旧面试案例](rsi-interview-history.md) · [各次历史结论](experiment-history.md) · [全系统选型与压力测试](../../docs/phase2/evidence/2026-12-19-system-audit.md)

[双城改期、空搜与顺序盲测](../../docs/phase2/evolution/stream/README.md) · 前一批见[日本两周旅行与模型自进化](../../docs/phase2/evolution/fortnight/README.md)，包括换酒店、航班取消、途中改车与重复对照。

## 产品与评测

| 想核对的问题 | 从哪里读起 |
| --- | --- |
| 酒店为什么这样排序？为什么有效报价一度选不上？ | [排序回放](../../docs/phase2/evidence/phase3-hotel-display.md) · [HTTP 422 诊断](../../docs/phase2/evidence/phase3b-hotel-422.md)及[受控重放数据](../../docs/phase2/evidence/phase3b-hotel-422.json)。最终修复和实库回归见[复盘](experiment-history.md)。 |
| 规则是否既能拦住错误也能放过合规行程？本机模型能承担哪些任务？ | [离线规则题](../../docs/phase2/evidence/rules-v1.md) · [本机模型作为 Agent 的验证](../../docs/phase2/evidence/local-agent-a7-v1.md) · [中文软性条目的决策模型体检](../../docs/phase2/evidence/local-decision-health-v1.md) |
| 怎么读 Skill 的加载率，哪些步骤适合按需加载？ | [标签与统计口径](../../docs/handbook/guides/evaluation.md#怎样读-skill-的命中率) · [早期触发体检](../../docs/phase2/evidence/skill-trigger-fixture-v1.md) · [三组各 22 题的放置对照](../../docs/phase2/evidence/p2v2-skill-placement.md) |
| 商业期望分的口味参数怎样定，能解释到什么程度？ | [合成数据试算](../../docs/phase2/evidence/commerce-calibration-synthetic-v1.md) · 乐天快照[初版校准](../../docs/phase2/evidence/commerce-calibration-rakuten-v1.md)、[v2](../../docs/phase2/evidence/commerce-calibration-rakuten-v2.md)和[最终参数溯源与 v3 验收](../../docs/phase2/evidence/commerce-calibration-rakuten-v3.md) |
| 商业政策参数为何沿用先验？ | [合成数据扫描](../../docs/phase2/evidence/commerce-policy-synthetic-v1.md) · 乐天快照[初次扫描](../../docs/phase2/evidence/commerce-policy-rakuten-v1.md)与[v2 政策前沿](../../docs/phase2/evidence/commerce-policy-rakuten-v2.md) |

## 自进化实验的先后顺序

下表按时间区分题库修复前的小样本、正式验证与后来的 B2 续跑。查阅历史数据时，先看同一行的判定口径。三版实测候选的内容与哈希收在[候选归档](../../docs/phase2/evolution/p2v2/README.md)。

| 当时在验证什么 | 结论与依据 |
| --- | --- |
| 1. 小样本能否跑通闭环？ | 题库修复前的结果仅供追溯试跑与费用。[试跑办法](../../docs/phase2/operations/small-experiments.md) · [基线](../../docs/phase2/evidence/small-baseline-v1.md) · [first](../../docs/phase2/evidence/evolution-first-small-v1.md) · [guarded](../../docs/phase2/evidence/evolution-guarded-small-v1.md) · [小样本对照](../../docs/phase2/evidence/evolution-comparison-small-v1.md) |
| 2. 改整段 Skill 和只改一句，各自带来了什么？ | 冻结题库划为反思 61、验证 60、留出 80 道。两版候选在公开验证多过了题，在留出盲测都低于基线。[反思基线](../../docs/phase2/evidence/p2v2-baseline.md) · [公开验证](../../docs/phase2/evidence/p2v2-validation.md) · [留出结果](../../docs/phase2/evidence/p2v2-holdout.md) · [两版对照](../../docs/phase2/evidence/p2v2-evolution-comparison.md) · [第七批交回范围](../../docs/phase2/evidence/batch7-close.md) |
| 3. 产品修复后，反思基线本身波动多少？ | [预先登记的比较方案](../../docs/phase2/operations/phase3-comparison-protocol.md) · [第三阶段起点与首次筛选记录](../../docs/phase2/evidence/phase3-evolution-history.md) · [B0/B1 原判](../../docs/phase2/evidence/phase3-reflection.md)、[逐题记录](../../docs/phase2/evidence/phase3-reflection-trials.json)及[汇总](../../docs/phase2/evidence/phase3-reflection-metrics.json) |
| 4. 两条即时提示为什么先被筛掉，后来又进入实跑？ | [冻结提议](../../docs/phase2/evidence/phase3-proposals.json) · [初次筛选](../../docs/phase2/evidence/phase3-candidate-screen.md)及[数据](../../docs/phase2/evidence/phase3-candidate-screen.json) · [终态口径重新筛选](../../docs/phase2/evidence/phase3b-screen.json) · [B1 限定改程重判](../../docs/phase2/evidence/phase3b-regrade.md)及[逐题数据](../../docs/phase2/evidence/phase3b-regrade.json) |
| 5. B2 如何判定停在关卡一？ | [续跑结果与基线波动](../../docs/phase2/evidence/phase3b-results.md) · [关卡逐项结果](../../docs/phase2/evidence/phase3b-p3-results.json) · [终态失败归因](../../docs/phase2/evidence/phase3b-final-diagnosis.json) · [实测 B2 候选包](../../docs/phase2/evolution/p2v2/b2/README.md)。B2 的验证和留出均未启动。 |

[阶段案例](../../docs/phase2/final-results.md#从用户体验核对动作是否有价值)串起可复述的工程问题与证据。[评分调研笔记](../phase1/research/judge-scoring-notes)保存了设计参考，[候选审核说明](../../docs/phase2/evolution/README.md)解释了审核材料的用途。
