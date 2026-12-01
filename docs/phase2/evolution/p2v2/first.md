# 第六批 first 候选 Skill 审核

VERIFIED · 反思来源 `20261129T085520Z-2b083f` · 基线证据提交 `7acb7d6`。

重写同一个局部改程 Skill。分别处理局部保留与最新条件下的完整重排，核对暂存后实际留下的景点、范围及缺项。

候选 `itinerary-revision` SHA-256 为 `374117f54d1c2197b58d61622bfffb57185a065141ff72d99c8eba99ed19b371`。

最终验收未通过，候选未合并。[验收与盲测](../../evidence/p2v2-evolution-comparison.md)

```diff
--- 原版/itinerary-revision.md
+++ 候选/itinerary-revision.md
@@ -1,10 +1,7 @@
-# 局部改程 v2
+# 局部改程候选

-用户要求只换一个项目、改一个时段、保留其余项目或修改现有正式行程时使用。
+先确认服务端当前条件版本和用户允许修改的范围。用户明确要求只换一个项目或时段时，锁定其他日期、时刻、顺序和住宿。需要确认选中的是哪个项目时，从当前草稿或正式版本取实际项目，不按地点名猜测或改动其他位置。

-先读取当前旅行条件并定位用户希望改变的日期和项目。已有正式版本时用get_saved_plan读取item_id再组装PlanPatch。
-只有未确认草稿时，按pending_draft.draft_id用present_travel_result读取旧草稿。保留未改项目的证据、时刻和住宿，仅将用户指定处换入新证据，用stage_plan_change的initial路径重新暂存。
-保留未要求改变的项目与用户锁定项；同一地点可能有多个不同item_id，不能按place_id一并删除。
-提出PlanPatch后校验营业时间、路段、时区和预算；冲突最多修复3轮，未知信息保留警告。
-直接stage_plan_change暂存并读取内置校验报告，无需先独立validate_itinerary；有冲突仅修受影响项目再暂存，未知保留。达到修复上限后用最近的draft_id调用present_travel_result展示并说明问题，conflict仍不能确认。
-只暂存草稿并展示差异，不代表用户已确认；正式保存走页面确认API。
+已有未确认草稿时按 pending_draft.draft_id 读现有行程，用 stage_plan_change 的 initial 路径重新暂存，保留未改项目原证据。已有正式版本时用 get_saved_plan 核对 item_id 后组装 PlanPatch。用户允许整段重排或条件失效使整段必须重排时，使用最新城市、日期和住宿证据，按当前节奏逐日填入不同的已核实景点，重点检查完整游览日是否仍有空缺。候选不足时按缺项日期的城市一次补查，已有可用证据先复用。
+
+暂存后读取服务端 validation、repairs 和实际保留条目。先处理硬冲突，再核对自动删减是否留下空缺或破坏修改范围，在服务端允许的修复额度内，只针对可改范围补足合适证据，再暂存并展示最终 draft_id。修复上限后展示最近草稿和缺项，未知按未知说明，含冲突不能确认。展示草稿始终等用户从页面确认后才算保存。
```
