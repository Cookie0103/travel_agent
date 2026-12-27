# 文档入口

运行本地 Agent 从[离线演示](../README.zh-CN.md#快速开始)开始。面试准备先读[自进化实现与 P-365 整程结果](phase2/final-results.md)，包含策略、Harness、Skill、回归依据和真实退化。

## 按问题查找

| 我想做什么 | 首选入口 |
| --- | --- |
| 安装环境、启动服务、查看开发命令 | [开发与运行手册](handbook/guides/development.md) · [开发命令](../scripts/README.md) |
| 从一次对话找到对应代码 | [架构地图](../ARCHITECTURE.md)列出请求、工具、数据库与用户确认链路。[系统白话讲解](handbook/guides/system-walkthrough.md)解释各环节。 |
| 修改代码、查工程约束与设计决定 | [工作流](handbook/execution/workflow.md) · [工程标准](handbook/execution/standards.md) · [长期方法](handbook/guides/reuse.md#项目长期方法约定2026-10-21) · [产品设计](handbook/design/README.md) · [ADR](handbook/adr/README.md) |
| 找某个测试、运行测试或评测 | [测试目录](../tests/README.md) · [测试环境和 CI](handbook/testing/README.md) · [评测程序入口](../eval/README.md) · [评测统计口径](handbook/guides/evaluation.md) |
| 查产品修复、评分依据或自进化实验的先后顺序 | [阶段证据索引](phase2/README.md)按问题组织原始记录。[阶段设计](phase2/design.md)定义规则、商业分与实验方法。 |
| 找某项任务的状态、排障过程或预算决定 | [开发计划](phase2/plans/2026-11-27-judge-evolution.md)集中维护任务表、每日进展、问题记录及 D1 预算决定。 |
| 查安全边界、故障恢复或已有阻塞 | [安全](handbook/SECURITY.md) · [可靠性](handbook/RELIABILITY.md) · [阻塞记录](blocked/README.md) |
| 读第一阶段的证据与研究 | [第一阶段归档](../archive/phase1/README.md)含旧路径对照表。 |

## 目录与维护

- [handbook/](handbook/README.md) 收跨阶段的设计、工程约束、运行与评测指南。
- [phase2/](phase2/README.md) 收本阶段设计、计划、证据、候选与结论。任务状态只在开发计划中维护，其他入口引用它。[记录规则](handbook/recording.md)
- [blocked/](blocked/README.md) 收验收缺项与本机环境阻塞记录。`assets/` 保存中英文项目首页使用的演示图片。
- 下一阶段建立时，将已结束阶段的文档迁入对应的 `archive/phaseN/docs/`，保留历史正文和路径对照，更新本页和[协作者入口](../AGENTS.md)。跨阶段确立的设计归入手册。新增文档从所属目录的入口链接，`dev check` 会核对已登记的文档入口。
