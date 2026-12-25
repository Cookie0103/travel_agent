# 自进化候选归档

三版候选都未通过验收，均未合并进正式 Skill。前两版从同一份局部改程 Skill 和 61 道反思基线出发；B2 在第三阶段将提示放入工具返回，归档保存实测包的原始字节。

| 候选 | 审核与归档 | 冻结结论 |
| --- | --- | --- |
| first，改整段 | [差异与原文哈希](first.md) | 新增营业时间拦截 |
| guarded，改一句 | [差异与原文哈希](guarded.md) | 目标违规未减半 |
| B2，事实待办与即时提示 | [两份原文件、哈希和正式 Skill 对照](b2/README.md) | 目标失败 15 次，高于关卡一上限 11 次 |

[前两版公开验证和留出结果](../../evidence/p2v2-evolution-comparison.md) · [三版最终结论](../../experiment-history.md)

2026-12-08 增加两组隔离配置，以正式工具作共同基线。[仅给事实](facts-only/feedback.json)会展示服务端查到的缺口，[限定改动范围的候选](scope-first/feedback.json)针对同一缺口增加一条修复指示。该候选的提示清单 SHA-256 为 `c903fd48041ac4e637e06972bebc5f4a9ca99b3ad1fa75a23431eb742c313261`。[试验登记及运行记录](../../plans/2026-11-27-judge-evolution.md#收尾后维护2026-12-08-酒店展示计分)

同日的[重复地点经验](contrast-repeat/feedback.json)从公开反思的成功与失败样例归纳，提示清单 SHA-256 为 `f62be5a6db699812027689495a5e7ed254a0af605922eab55886760c1c618c72`。两种候选都已做真实模型小试，均停在扩测门槛，[逐题证据](../../evidence/2026-12-08-feedback-pilots.json)记录了模型收件、再次暂存、整题结果与费用。
