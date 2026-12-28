# 自进化候选与历史审核

本目录含测试和复算读取的版本化文件。准备面试从[统一讲稿](../final-results.md)进入。P-365 的实际配置见[冻结策略](../evidence/monthly/return12-policy.json)，局部改程由 [v3](edit-program/v3.json) 重建。下文为早期候选审核流程。

`dev eval-evolve first` 和 `dev eval-evolve guarded` 在指定的 `.cache` 输出目录生成每条候选的 `review.md`。第二版另外保留成对结果 `pairs.json` 与四道闸结果。

公开审核页按每条候选一页放在这里。公开前删去原始对话、用户数据和供应商私有评分字段。每个纳入正式 Skill 的候选都需要用户审核，合并提交关联本页目录下的对应审核页。

[两版命令及参数](../../../eval/README.md#自进化候选)

[三版候选归档与验收结论](p2v2/README.md)

[步行换馆 V2 与 V3 的反例、规则和审核结果](walk-choice/README.md)。V3 通过局部回放门槛，未发布。两次实验的验证样本分开，V2 已知案例只作为 V3 的开发数据。
