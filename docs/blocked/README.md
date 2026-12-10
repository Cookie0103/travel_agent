# 阻塞与验收缺项

查任务状态、最近一次恢复和第二阶段的验收决定，请看[开发计划](../phase2/plans/2026-11-27-judge-evolution.md)。本页按尚缺的证据和已有处理记录索引。

## 尚缺外部输入的验收

[第一阶段角色校准](persona-calibration.md)记录了模型侧评分。真人配对为 0，仍缺最终角色选择和至少 20 条真人评分，因此无法得出人与模型的评分一致率。该项独立于已收尾的自进化实验。

## 环境与历史排障

| 入口 | 能查到什么 |
| --- | --- |
| [本机环境](environment.md) | 各机器在记录当时的 Docker、PostgreSQL、提交钩子故障与恢复经过。排查当前机器先运行 `uv run python scripts/dev.py doctor`。 |
| [Langfuse Cloud 接入](langfuse.md) | 从缺少配置，到 2026-10-04 验证上传、读回和页面展示的经过。 |
| [2026-10-03 M0.2](../../archive/phase1/docs/archive/blocked/2026-10-03-m02-live.md) | 真实调用授权如何解除，最小往返验证到哪一步。 |
| [2026-10-02 M0.1](../../archive/phase1/docs/archive/blocked/2026-10-02-m0-core.md) | 测试替身和格式化范围的故障与修复。 |

开发命令遇到 Docker 等环境问题会自动写入 `environment.md`。其他有待恢复的阻塞按 `<日期>-<主题>.md` 保存，关联任务状态写回开发计划。第一阶段旧记录里引用的根目录 `BLOCKED.md` 已迁入本目录。
