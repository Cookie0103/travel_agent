# 2026-12-18 未确认草稿局部改程

## 本次验证范围

基于开发分支 62b3294 的同一份草稿做确定性对照，使用本地 fixture、合成供应商和隔离 PostgreSQL。未调用付费模型或真实供应商，未读留出题。结果说明工具接受哪些改动、失败时怎样保留旧稿。模型选对工具的概率、多轮完成率和线上等待时间仍待独立测量。

## 问题与处理

- 原 `limited_edit_target` 漏掉“下午晚上照旧”和“下午晚上别动”。现覆盖删除、替换、餐次及这些保留表述。时间调整不当成换地点，换掉旧博物馆也不必再选博物馆。同一时段有两个景点时，“减掉一个点”须追问。
- 原范围比较能接受原样返回和小幅顺延。对识别出的单项动作，`stage_plan_change` 的 `draft_edit` 和旧 `initial` 在未确认初稿上共用终态校验。用户原话定范围，正式行程仍用原 `patch`。要求新地点身份与类别证据，其他项目保持起止时刻、顺序、说明、引用、住宿和锁定。新接口只传一项改动，兼容整稿路径按已核实的原时段保留稳定 ID。
- 草稿回顾过去一次最多检查 50 条证据。长行程超过 50 条后可能被误判为没有断点。现分批检查，只为被识别的局部请求附带目标日期的项目编号、地点证据编号、时间与锁定状态。无需额外展示旧稿。
- 新项与后继的入站路线须能核对。改动引入硬冲突时不启动可能挪动或删除原项目的自动修复。普通规划的修复仅在供应商启用单轮次数限制时检查剩余路段数。
- 暂存以会话锁核对本次发话前的草稿、当前草稿、条件修订号及有效期。删除或替换后，旧地点不会自然出现在新提案中。确认时沿用原发话记录复核旧地点，证据失效会拒绝保存。地图历史记录只有编号时，最多额外水合一个被替换或删除的地点。

## 复现与结果

在仓库根目录使用项目虚拟环境和隔离测试库。

```sh
.venv/bin/python -m pytest -q tests/unit/domain/test_draft_edits.py tests/unit/domain/test_limited_edit_target.py tests/unit/domain/test_schedule_rules.py tests/unit/domain/test_h6_rules.py tests/unit/domain/test_plans.py tests/unit/domain/test_condition_rules.py tests/unit/tools/test_evidence_ttl.py
.venv/bin/python -m pytest -q tests/integration/plans tests/integration/eval/test_p2v2_ramen.py tests/integration/eval/test_p2v2_solvability.py tests/integration/eval/test_p2v2_weak_agent.py
```

单元测试 140 项通过，PostgreSQL 集成测试 104 项通过。涉及的 9 个 Python 文件通过 Ruff 检查、格式检查和 mypy。新增 PG 对照在 `tests/integration/plans/test_draft_edits.py`。

| 同一基准上的动作 | 可观察结果 |
| --- | --- |
| 旧地点原样提交、把公园换成另一座公园冒充室内博物馆 | 拒绝，旧草稿仍是最新稿 |
| 用有效室内博物馆替换，重复调用一次 | 只产生一个 update，重试返回同一草稿，确认后版本为 1 |
| 显式删除和旧整稿删除，随后令被删地点证据失效 | 两种入口均只有一个 remove，其余 ID 不变，确认失败且正式版本为 0 |
| 补入晚餐，依次提供缺失、45 分钟、10 分钟路线，实际空档 30 分钟 | 前两次分别返回缺路线和路程过长，最后只新增一个餐厅，原景点不动 |

诊断标签区分 `draft_edit_base`、`draft_edit_intent`、`draft_edit_goal:ambiguous`、`draft_edit_goal:same_place`、`draft_edit_goal:category`、`draft_edit_goal:outside`、`draft_edit_goal:routes` 和 `draft_edit_conflict:route_gap` 等。失败只表明当前证据或候选无法通过，不推断所有备选均无解。

当前意图识别针对明确日期、时段或餐次的中文请求。任意多目标编辑、整日重排和酒店变更继续沿用原有流程。基线按用户发话前最新未确认草稿确定，尚无单独的用户已读回执。通过测试不代表所有自然表述都能被识别。
