# 旅行 Agent 评测与自进化

**先读[自进化实现与 P-365 整程结果](final-results.md)**。从一条必去约束讲清策略搜索、工具执行和实验验收。[一分钟讲稿](cases/2026-11-27-judge-evolution.md)用于口述和追问。

- [题库与判分规则](design.md#独立端到端评测)说明每道题的判据和防泄漏做法。
- [历史对照复算](operations/small-experiments.md#p-335-历史系统对照)说明如何核对版本、真实请求和分母。
- [开发计划](plans/2026-11-27-judge-evolution.md)记录实施顺序、预算与故障。

<details>
<summary>历史实验与专项排障索引（单独统计）</summary>

[封存实验和上游代码](../../archive/phase2/rsi-experiments.md) · [旧面试案例](../../archive/phase2/rsi-interview-history.md) · [各次历史结论](experiment-history.md) · [全系统选型与压力测试](evidence/2026-12-19-system-audit.md)

[双城改期、空搜与顺序盲测](evolution/stream/README.md) · 前一批见[日本两周旅行与模型自进化](evolution/fortnight/README.md)，包括换酒店、航班取消、途中改车与重复对照。

## 产品与评测

| 想核对的问题 | 从哪里读起 |
| --- | --- |
| 酒店为什么这样排序？为什么有效报价一度选不上？ | [排序回放](evidence/phase3-hotel-display.md) · [HTTP 422 诊断](evidence/phase3b-hotel-422.md)及[受控重放数据](evidence/phase3b-hotel-422.json)。最终修复和实库回归见[复盘](experiment-history.md)。 |
| 规则是否既能拦住错误也能放过合规行程？本机模型能承担哪些任务？ | [离线规则题](evidence/rules-v1.md) · [本机模型作为 Agent 的验证](evidence/local-agent-a7-v1.md) · [中文软性条目的决策模型体检](evidence/local-decision-health-v1.md) |
| 怎么读 Skill 的加载率，哪些步骤适合按需加载？ | [标签与统计口径](../handbook/guides/evaluation.md#怎样读-skill-的命中率) · [早期触发体检](evidence/skill-trigger-fixture-v1.md) · [三组各 22 题的放置对照](evidence/p2v2-skill-placement.md) |
| 商业期望分的口味参数怎样定，能解释到什么程度？ | [合成数据试算](evidence/commerce-calibration-synthetic-v1.md) · 乐天快照[初版校准](evidence/commerce-calibration-rakuten-v1.md)、[v2](evidence/commerce-calibration-rakuten-v2.md)和[最终参数溯源与 v3 验收](evidence/commerce-calibration-rakuten-v3.md) |
| 商业政策参数为何沿用先验？ | [合成数据扫描](evidence/commerce-policy-synthetic-v1.md) · 乐天快照[初次扫描](evidence/commerce-policy-rakuten-v1.md)与[v2 政策前沿](evidence/commerce-policy-rakuten-v2.md) |

## 自进化实验的先后顺序

下表按时间区分题库修复前的小样本、正式验证与后来的 B2 续跑。查阅历史数据时，先看同一行的判定口径。三版实测候选的内容与哈希收在[候选归档](evolution/p2v2/README.md)。

| 当时在验证什么 | 结论与依据 |
| --- | --- |
| 1. 小样本能否跑通闭环？ | 题库修复前的结果仅供追溯试跑与费用。[试跑办法](operations/small-experiments.md) · [基线](evidence/small-baseline-v1.md) · [first](evidence/evolution-first-small-v1.md) · [guarded](evidence/evolution-guarded-small-v1.md) · [小样本对照](evidence/evolution-comparison-small-v1.md) |
| 2. 改整段 Skill 和只改一句，各自带来了什么？ | 冻结题库划为反思 61、验证 60、留出 80 道。两版候选在公开验证多过了题，在留出盲测都低于基线。[反思基线](evidence/p2v2-baseline.md) · [公开验证](evidence/p2v2-validation.md) · [留出结果](evidence/p2v2-holdout.md) · [两版对照](evidence/p2v2-evolution-comparison.md) · [第七批交回范围](evidence/batch7-close.md) |
| 3. 产品修复后，反思基线本身波动多少？ | [预先登记的比较方案](operations/phase3-comparison-protocol.md) · [第三阶段起点与首次筛选记录](evidence/phase3-evolution-history.md) · [B0/B1 原判](evidence/phase3-reflection.md)、[逐题记录](evidence/phase3-reflection-trials.json)及[汇总](evidence/phase3-reflection-metrics.json) |
| 4. 两条即时提示为什么先被筛掉，后来又进入实跑？ | [冻结提议](evidence/phase3-proposals.json) · [初次筛选](evidence/phase3-candidate-screen.md)及[数据](evidence/phase3-candidate-screen.json) · [终态口径重新筛选](evidence/phase3b-screen.json) · [B1 限定改程重判](evidence/phase3b-regrade.md)及[逐题数据](evidence/phase3b-regrade.json) |
| 5. B2 如何判定停在关卡一？ | [续跑结果与基线波动](evidence/phase3b-results.md) · [关卡逐项结果](evidence/phase3b-p3-results.json) · [终态失败归因](evidence/phase3b-final-diagnosis.json) · [实测 B2 候选包](evolution/p2v2/b2/README.md)。B2 的验证和留出均未启动。 |

[阶段案例](cases/2026-11-27-judge-evolution.md)串起可复述的工程问题与证据。[评分调研笔记](../../archive/phase1/research/judge-scoring-notes/)保存了设计参考，[候选审核说明](evolution/README.md)解释了审核材料的用途。

</details>
