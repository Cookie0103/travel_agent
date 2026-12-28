# 评测入口与不变量

## 现在怎样评测

[P-365 结果与面试口径](../docs/phase2/final-results.md) · [冻结读取](evolve/policy.py) · [策略重建](evolve/policy_search.py) · [判据](../docs/phase2/design.md#p-365-已知旅程模型回归) · [复算代码](../scripts/devtools/rsi_regression_review.py)

- 201 道多轮任务用于历史自进化，含 61 道反思、60 道验证、80 道留出。留出题在此仓库只有登记信息。
- [305 道验收题](cases/business305/manifest.json)按[月测清单](v3/monthly.py)分为 205 道[局部诊断](v3/monthly_checks.py)和 100 道独立旅程。只对抽中的端到端任务每版独立跑 3 次。[P-365](../docs/phase2/final-results.md#最新实测与验收目标) 以 pass^3 为首要指标，计三次都成功的旅程比例，目标至少 65%。同时报告 pass@1（成功会话数除以全部会话数）、pass@3（至少成功一次的旅程比例）和原有稳定旅程的损失。任一版漏跑就不发整组分数。
- 用同一次任务的状态和工具轨迹解释失败。历史 411 道规则、180 道商业用例另有来源，这 591 道没并到 305 分母里，也不追加单独模块评测。

```sh
uv run python scripts/dev.py eval-business --audit
uv run python scripts/dev.py eval-business --sample --audit
uv run python -m scripts.devtools.rsi_preflight
```

前两项离线检查题库和部分供给条件。最后一项默认只读复算 P-365，等价于 `--known-regression`。输出 12 条完整旅程的成功率、耗时与门槛，`regular_subset` 单列事后选取的常规范围。输出后返回 1 表示批次关闭且未通过晋级条件。复算还会核对六项配置和实际加载的 Skill 正文指纹。新电脑使用仓库脱敏归档即可，追加 `--diagnose` 可选看搜索记录。只有原始回执齐全时才用 `--verify-local`。缺少回执会返回 2。旧版离线比较须指定 `--legacy-comparison`，更早的协议用 `--history` 或对应专项参数。

## 自进化代码阅读顺序

先看 [必去策略搜索](evolve/visit_search.py) 如何在[回放](evolve/visit_replay.py)中选规则，再看 [工具分派](../backend/tools/travel.py) 和 [事务测试](../tests/integration/eval/test_visit_policy.py)。[最终验收](evolve/stability_target.py)另行计算整程退化。冻结读取不运行搜索。已装配、已触发、单独提高指标是三种不同结论。

## 目录

```text
eval/
  cases/       题库数据（jsonl）与冻结清单，见 cases/README.md
  core/        各套评测共用的底座：题目结构与加载（cases、suites）、每题独立的临时库（database）、
               初始状态与事后断言（state）、live 防护（guard）、重复与测量摘要（report）
  grading/     确定性打分与指标：规则评分（graders）、调用证据（metrics）、业务分项（business_metrics）、
               记忆指标（memory_metrics）、声明一致性（claims）、失败归因（diagnostics）、内容评审（content）
  rules/       旅行规则用例及其离线验收报告
  commerce/    商业期望分、冻结参数、校准、历史展示回放与配对分析
  evolve/      从反思记录生成 Skill 候选、比较两版方案、生成审核材料；edit_replay 做局部改程离线对照
  judging/     模型辅助评审与人工校准（v2 时期）：judge、persona、calibration、human_sheet、event_summary
  simulator/   多轮合成用户（v2 时期）：run、metrics、failures
  v1v2/        旧套件入口 run.py：legacy / frozen / v2 / v2-memory
  v3/          现行的脚本化用户多轮评测：cases、tiers、user、run、score、judge、report
```

从现有数据查结果，先看[阶段结论](../docs/phase2/final-results.md)；查运行方法与报告口径，见[评测指南](../docs/handbook/guides/evaluation.md#第二阶段命令)。

## 命令

第二阶段的多轮评测入口为 `uv run python scripts/dev.py eval-v3`，默认离线。DeepSeek 的历史预算见[开发计划 §2 D1](../docs/phase2/plans/2026-11-27-judge-evolution.md#2-待用户决定)。

旧版套件同样支持离线运行。历史 30 例用 `uv run python -m eval.v1v2.run --database`，冻结 40 例的三次重复用 `uv run python -m eval.v1v2.run --suite frozen --database --split test --repeat 3`。

V2 套件：`--suite v2`（交互/故障恢复）、`--suite v2-memory`（确认记忆），封装为 `dev.py eval-v2` / `eval-memory`；模拟用户评测 `dev.py eval-simulator`；报告含 pass@1 / pass@k / pass^k。用法与授权见 [V2 评测指南](../docs/handbook/guides/evaluation.md#v2-评测套件模拟用户与-passk入口)和 [操作手册](../archive/phase1/docs/operations/interaction-memory-eval.md#v2评测与恢复)。

v3 默认加载 [p2v2 反思题](cases/README.md#第二阶段多轮题)，用 `--split validation` 选择验证题。旧 30 道 v3 冒烟题仍可显式用 `--cases eval/cases/v3.jsonl` 加载。

静态供给核对使用 `uv run python scripts/dev.py eval-v3-feasibility --cases <题库.jsonl>`。输入可在仓库外，文件名以连字符开头时可用 `--cases=-文件名.jsonl`。输出每行三列，分别是题号、检查 ID 和可行性，以制表符分隔。

检查重用合成酒店报价、首个可用预算放宽档、目录别名和天气日历。酒店家数按不同酒店计算，放宽后的家数按接受档内重新报价。只有题设或终态硬条件能确定相关供给时才给结果，实际对话能否到达该状态仍由离线试验验证。退出码 0 表示已检查项可行，1 表示存在不可行项，2 表示文件为空、输入无效或程序未能完成。
v3 注意：
- 时间策略：`patience_s` / `ttfua_s` 默认 null，只记录延迟（TTFUA、每轮耗时、校验/修复轮次），不取消、不进 success；profile 自带的 run 超时仍生效（命中记 `infra_error:timeout`）。题目显式设 `patience_s` 才会超时取消并记 abandoned；设了 `ttfua_s`/`patience_s` 才会推 `within_time`。报告里的 Success@T 仅供参考（“若设上限 T 会怎样”）。
- `--max-cny` 可选，默认不设上限；设了则是软上限，只在 trial 之间检查，最多超出一个 trial。每个 trial 前复核预算授权。成本取 trial 前后账本差，含 LLM 兜底和 rubric 评审调用（同一账本）。
- 第二阶段关闭付费 Rubric 评审。`--no-judge` 只兼容旧命令，`--judge-check` 会拒绝运行。判分以工具事件和最终状态为准。
- 中断后怎么接着跑：被 Ctrl-C/SIGTERM 打断、`--max-cny` 到顶、授权失败，或连续 2 个 trial 以限额类 infra_error（`rate_limited`、`service:429`）结束（停止原因 `quota_suspected:<code>`）时，已完成的 trial 已写入 `trials.jsonl`，报告也会照常生成，结尾打印“接着跑：…”命令。用 `dev.py eval-v3 --resume <run_dir> [原来的参数]` 续跑：跳过已完成（成功或真实失败）的 trial，重跑缺失或带 infra_error 的 trial（旧行保留，报告以最新一行为准）；题库文件内容/所选 case-id/live 模式与原运行不一致会拒绝（退出码 2），确认无误加 `--resume-force`。`--max-cny` 的累计花费在每次续跑时重新计数。退出码：0 正常/到费用上限，1 疑似额度耗尽或授权失败，130 被中断。
- 人工校准：每个 trial 的可读对话写到 `.cache/eval-v3/<run>/transcripts/`（私有）。`python -m eval.v3.judge sheet <run_dir>` 导出两位评审的打分表（不含评审结论）；填完后 `python -m eval.v3.judge agree <run_dir> <sheet.csv>` 输出逐项一致率与 Cohen kappa（忽略 unknown），并列出评审与两位人工都 ≥80%（且每对≥5条）的项。
- 声明一致性事实按“该轮结束时”的服务端状态逐轮计算（累计展示过的酒店卡、当前会话已选酒店、当前用户已生效记忆）；“在预算内”只看到该轮为止展示过的全部卡片，不区分声明具体指哪一张。live 下 L3 快照缺失记为 `infra_error:prompt_snapshot_missing`（`l3_source=missing`），不算记忆失败。

`eval.compare` / `eval.assess` / 分诊、重算分、重发分数入口已于2026-10-20移除（见git历史）。

## 自进化候选

运行 `uv run python scripts/dev.py eval-walk-replay` 依次生成两个隔离的步行换馆策略与对照结果。V2 只选择先查哪段。V3 仅在明确授权可互换时选择先试哪家，V2 的验证数据只进入 V3 开发，不进入新验收。详见[审核页](../docs/phase2/evolution/walk-choice/README.md)。旧的时隙策略继续用 `eval-edit-replay` 复现。

- 第一版用 `dev eval-evolve first --baseline RUN --proposal PROPOSAL.json --output .cache/phase2/evolution-round-1`。提案包含 `skill`、`markdown`、`trigger`、`self_assessment`。获授权的反思可显式用 `--use-codex`，它从反思组读取投影后的对话和 Skill。
- 第二版用 `dev eval-evolve guarded --reflection-run REFLECTION --baseline VALIDATION --edit EDIT.json --output .cache/phase2/evolution-guarded-1`。编辑包含 `skill`、`old`、`new`。新增 Skill 的触发条件、三个触发用例与无法复用现有 Skill 的原因见 `GuardedEdit`。
- 两个命令沿用基线的题目、种子、重复次数和本机运行方式。需要复用已有成对数据时传 `--candidate-run RUN`，命令校验评测清单与实际候选内容。原始数据、候选和审核页留在指定的本机输出目录。提请用户审核的页面见[自进化候选审核](../docs/phase2/evolution/README.md)。
- 已归档 v1 的成对结果用 `--archived-v1 --candidate-run RUN` 复核，输入使用已有的同一分区记录与提案。

## 评测边界

调用链：load_suite → temporary_database → database_evaluation → prepare/observe/assess → grade → report。
数据库、工具、规则与SDK复用业务入口；每轮身份独立，setup不计成绩。
冻结test不用于调优；原始回答/附件/会话只留私有.cache，公共报告脱敏。
规则失败、运行错误、未执行和unknown分别统计；费用保持原币种。
业务分项复用当前PG校验；partial不当完整约束通过，未观测恢复不算成功，旧记录不补造。
FixtureRuntime仅证明设施，不代表模型效果；规则通过不等于事实正确。

- [运行、对照配置、参数与事实评审详解](../docs/handbook/guides/evaluation.md)。
- [固定温度语气/内容辅助评分与真人校准](judging/README.md)。
- [测试总览](../docs/handbook/testing/README.md)。
- [验收测试矩阵](../docs/handbook/execution/verification.md)。
- [当前进度与恢复点：批次索引](../docs/handbook/recording.md#批次索引)（旧执行计划已归档）。
