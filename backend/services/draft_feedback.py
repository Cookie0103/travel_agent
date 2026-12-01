"""隔离评测工具调用时的服务器事实，同时用于离线回放和即时提示。"""

from datetime import UTC, datetime
from uuid import uuid4

from backend.domain.draft_feedback import SCOPE_NAMES, FeedbackFrame, minimum_place_gaps
from backend.domain.execution import RunContext
from backend.domain.hotel_flow import current_picks, flow_from_details, is_skipped, lodging_segments
from backend.domain.plans import EVALUATION_DRAFT_SCOPE, PlanDraft, PlanItem
from backend.persistence import operations, plans, travel
from backend.services.common import transaction
from backend.services.conversation import stored_state
from backend.services.travel import TravelService, request_from_row

FEEDBACK_EVENT = "evaluation_feedback_observation"
FEEDBACK_SCOPE = "evaluation_feedback_scope"
STATE_TOOLS = frozenset(
    {
        "update_travel_request",
        "update_conversation_state",
        "select_hotel_from_chat",
        "present_travel_result",
        "get_saved_plan",
    }
)


async def observe_feedback(
    service: TravelService,
    context: RunContext,
    tool: str,
    *,
    staged: PlanDraft | None = None,
    selection_required: bool = False,
    archive: bool = False,
) -> FeedbackFrame:
    async with transaction(service.database) as db:
        row = await travel.read_request(db, context)
        if row is None:
            return FeedbackFrame()
        request = request_from_row(row)
        current = request.model_dump(mode="json", include=set(SCOPE_NAMES))
        flow = flow_from_details(row.request_details)
        picks = current_picks(flow, request)
        missing = []
        if (
            selection_required or "itinerary" in stored_state(row).pending_tasks
        ) and not is_skipped(flow, request):
            missing = [
                f"{s.city} {s.arrive} 至 {s.depart} 尚未选酒店"
                for s in lodging_segments(request)
                if s.arrive not in picks
            ]
        draft = staged
        if draft is None:
            saved = await plans.latest_draft(db, context)
            draft = PlanDraft.model_validate(saved.payload) if saved else None
        frame = FeedbackFrame(
            current_scope=current,
            missing_stays=missing,
            picked_hotels=[str(p.evidence_id) for p in picks.values()],
        )
        if draft:
            key = str(draft.draft_id)
            old_scope = await operations.result(db, context.session_id, FEEDBACK_SCOPE, key)
            if staged and old_scope is None:
                original = await operations.result(
                    db, context.session_id, EVALUATION_DRAFT_SCOPE, key
                )
                old_scope = {**current, **(original or {})}
                operations.save(db, context.session_id, FEEDBACK_SCOPE, key, old_scope)
            frame.original_scope = old_scope or await operations.result(
                db, context.session_id, EVALUATION_DRAFT_SCOPE, key
            )
            frame.draft_hotels = [str(stay.hotel_evidence_id) for stay in draft.content.hotel_stays]
            if draft.content.hotel_evidence_id:
                frame.draft_hotels.append(str(draft.content.hotel_evidence_id))
        if staged:
            frame.checks = list(staged.validation.checks)
            items = staged.content.items
            rows = await travel.find_evidence(db, context, [i.place_evidence_id for i in items])
            names = {}
            identities = {}
            for evidence in rows:
                record = travel.evidence_from_row(evidence)
                identities[evidence.id] = record.entity_id
                value = record.value
                if isinstance(value, dict):
                    names[evidence.id] = str(value.get("name") or record.entity_id)

            frame.below_minimum = minimum_place_gaps(
                request.start_date, request.end_date, items, identities
            )

            def item_label(item: PlanItem) -> str:
                place = names.get(item.place_evidence_id, str(item.place_evidence_id))
                return f"{item.start:%Y-%m-%d %H:%M} {place}"

            frame.item_labels = {f"item:{n}": item_label(item) for n, item in enumerate(items)}
            frame.changes = [
                item_label(item)
                for change in staged.changes
                for item in (change.before, change.after)
                if item is not None
            ]
        if archive:
            operations.save(
                db,
                context.session_id,
                FEEDBACK_EVENT,
                uuid4().hex,
                {
                    "run_id": str(context.run_id),
                    "time": datetime.now(UTC).isoformat(),
                    "tool": tool,
                    "frame": frame.model_dump(mode="json"),
                    "staged": staged.model_dump(mode="json") if staged else None,
                },
            )
        return frame
