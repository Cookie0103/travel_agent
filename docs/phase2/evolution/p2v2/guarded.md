# 第六批 guarded 候选 Skill 审核

VERIFIED · 反思来源 `20261129T085520Z-2b083f` · 基线证据提交 `7acb7d6`。

保留触发路由和其余句子。只把读取变更范围的一句补充为全量重排时检查每个完整游览日的实际覆盖。

候选 `itinerary-revision` SHA-256 为 `18a5737daec1574bd880b37b8c1c3b35b8531ccb78dac6f22159861be422624f`。

最终验收未通过，候选未合并。[验收与盲测](../../evidence/p2v2-evolution-comparison.md)

```diff
--- 原版/itinerary-revision.md
+++ 候选/itinerary-revision.md
@@ -2,7 +2,7 @@

 用户要求只换一个项目、改一个时段、保留其余项目或修改现有正式行程时使用。

-先读取当前旅行条件并定位用户希望改变的日期和项目。已有正式版本时用get_saved_plan读取item_id再组装PlanPatch。
+先读取当前旅行条件并定位用户允许改变的日期和项目，整段重排时逐日核对完整游览日有足够不同的已核实景点并读取暂存后实际保留的条目，指定只改一处时保留其他日期、时段和住宿。已有正式版本时用get_saved_plan读取item_id再组装PlanPatch。
 只有未确认草稿时，按pending_draft.draft_id用present_travel_result读取旧草稿。保留未改项目的证据、时刻和住宿，仅将用户指定处换入新证据，用stage_plan_change的initial路径重新暂存。
 保留未要求改变的项目与用户锁定项；同一地点可能有多个不同item_id，不能按place_id一并删除。
 提出PlanPatch后校验营业时间、路段、时区和预算；冲突最多修复3轮，未知信息保留警告。
```
