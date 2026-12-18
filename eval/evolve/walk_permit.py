"""评测专用的局部换点候选。允许集合只能由已确认的页面选择提供。"""

from dataclasses import dataclass
from uuid import UUID

from backend.domain.execution import RunContext
from backend.domain.plans import DraftEditStage, PlanDraft, UpdateItem
from backend.tools.contracts import ToolExecutor, ToolResult


@dataclass(frozen=True)
class PlaceEditPermit:
    context: RunContext
    draft: PlanDraft
    target: UUID
    choices: frozenset[UUID]

    def allows(self, context: RunContext, change: DraftEditStage) -> bool:
        op = change.operation
        if (
            context != self.context
            or change.draft_id != self.draft.draft_id
            or change.expected_revision != self.draft.request_revision
            or not isinstance(op, UpdateItem)
            or op.item_id != self.target
            or op.item.place_evidence_id not in self.choices
        ):
            return False
        old = next((i for i in self.draft.content.items if i.item_id == self.target), None)
        if not old or old.locked:
            return False
        return op.item == old.proposed().model_copy(
            update={
                "place_evidence_id": op.item.place_evidence_id,
                "route_evidence_id": op.item.route_evidence_id,
            }
        )

    async def stage(
        self, executor: ToolExecutor, context: RunContext, change: DraftEditStage
    ) -> ToolResult:
        if not self.allows(context, change):
            return ToolResult(
                {},
                code="blocked",
                detail=("outside_selection",),
                suggestion="请保留原稿，只能在本轮确认的候选内换点，其他安排保持原样。",
            )
        # 原工具仍核对当前草稿、所有权、锁、证据有效期及路线。
        return await executor.execute(
            context, "stage_plan_change", {"change": change.model_dump(mode="json")}
        )
