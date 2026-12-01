# 第二阶段：评判打分与自进化

2026-11-27 起。第一阶段做出了可运行、可评测的旅行 Agent；这一阶段回答“它做得好不好、怎么让它自己变好”。

## 读的顺序

先读[一页最终结论](final-results.md)，再按需查设计或过程证据。

1. [设计](design.md)：五条工作线各自怎么设计。先看第 0 节的总览图。
2. [开发计划](plans/2026-11-27-judge-evolution.md)：任务表、待决定事项、每日进展、问题解决记录。**任务状态只在这里改。**
3. 需要查依据时：[调研笔记](../../archive/phase1/research/judge-scoring-notes/)（9 篇，按主题分）。
4. 规则和系统说明：[手册](../handbook/README.md)。

## 这个目录放什么

```text
phase2/
  README.md      本页
  design.md      本阶段的设计（唯一来源）
  plans/         开发计划，一个批次一份：<开始日期>-<主题>.md
  evidence/      脱敏证据：参数定参报告、评测汇总、对照实验表（开发中产生）
  operations/    命令与原始过程（开发中产生）
  evolution/     自进化每条候选修改的审核页（开发中产生）
  cases/         面试案例（对应的问题记录全部完成后再写）
```

后四个目录在第一次需要时创建，并在本页补一行说明里面的文件。

[D9 小样本复核入口](operations/small-experiments.md)记录固定样本和运行方式，[面试案例](cases/2026-11-27-judge-evolution.md)收录已有证据的案例。

[自进化候选审核](evolution/README.md)记录本地审核页位置和对外可提交的内容。

第六批 v2.1 评测证据见[反思基线](evidence/p2v2-baseline.md)、[三版本验证](evidence/p2v2-validation.md)、[自进化对照](evidence/p2v2-evolution-comparison.md)和[留出盲测](evidence/p2v2-holdout.md)。

第七批离线校验见[口味校准 v2](evidence/commerce-calibration-rakuten-v2.md)和[政策前沿 v2](evidence/commerce-policy-rakuten-v2.md)。

[E5 缩小版放置对照](evidence/p2v2-skill-placement.md)复用公开 C 基线并运行两个隔离提示变体。

## 五条工作线

| 工作线 | 一句话 | 设计 |
| --- | --- | --- |
| 规则校验 | 修 3 个现有问题，新增 18 条规则，只用代码判 | [§1](design.md#1-规则校验) |
| 商业期望分 | 下单概率 × 综合收益 × 信任折扣；参数有来源、定参防过拟合 | [§2](design.md#2-商业期望分) |
| Skill 分层 | 每条指令放到该放的地方；新 Skill 只由失败记录催生 | [§3](design.md#3--skill-分层) |
| 自进化 | 按违规和分数提议改 Skill；两版对照实验 | [§4](design.md#4-自进化) |
| 评测集 | 规则题约 600 道 + 多轮题 201 道，分反思、验证、留出三份 | [§5](design.md#5-评测集) |

第三阶段在同一组 61 道反思题上实测 305 次，含续跑 B2 的 122 次。[续跑结果](evidence/phase3b-results.md)记录关卡一的最终结论。[完整复盘](evidence/phase3-evolution-history.md)串起了历史候选、产品修复、[逐题对照](evidence/phase3-reflection.md)和[新候选的免费筛选](evidence/phase3-candidate-screen.md)。
