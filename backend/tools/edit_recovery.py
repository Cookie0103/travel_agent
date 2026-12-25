"""隔离评测的受限恢复。只接受失败后的原补丁，复用当前会话、时段、证据与验证链。"""

from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.draft_edits import edit_goal
from backend.domain.edit_recovery import Program, Result, Window, eligible_window, recover
from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext
from backend.domain.itinerary import RouteEstimate, RouteInput, RouteLeg
from backend.domain.plans import DraftEditStage, StageInput, UpdateItem
from backend.services.common import transaction
from backend.services.planning import PlanningService, limited_edit_source
from backend.services.plans import _edit_base

RECOVERABLE = frozenset(
    {
        "draft_edit_goal:time",
        "draft_edit_goal:note",
        "draft_edit_goal:routes",
        "draft_edit_conflict:route_departure",
        "draft_edit_conflict:route_scope",
    }
)


async def repair_edit(
    planning: PlanningService,
    context: RunContext,
    args: StageInput,
    program: Program,
    history: tuple[UUID, ...],
    admit: Callable[[], bool],
) -> Result:
    travel = planning.travel
    change = args.change
    skip = Result(None, (), 0)
    if (
        not travel.live
        or travel.live.data_mode != "synthetic"
        or not isinstance(change, DraftEditStage)
        or not isinstance(change.operation, UpdateItem)
    ):
        return skip
    op = change.operation
    request = await planning.current(context, change.expected_revision)
    if not request.transport:
        return skip
    async with transaction(travel.database) as db:
        scope = await limited_edit_source(db, context)
        if not scope:
            return skip
        text = scope.user_text or ""
        goal = edit_goal(text)
        if not goal or goal.remove or goal.meal:
            return skip
        base = await _edit_base(db, context, request, scope.created_at, change, None)
    content = base.content
    supplied = (op.item.route_evidence_id, change.next_route_evidence_id)
    ids = tuple(
        dict.fromkeys(
            (
                *[i.place_evidence_id for i in content.items],
                op.item.place_evidence_id,
                *(k for k in supplied if k),
                *history,
            )
        )
    )
    facts: list[EvidenceRecord] = []
    for offset in range(0, len(ids), 50):
        facts.extend(await travel.resolve_evidence(context, ids[offset : offset + 50]))
    places = {
        f.evidence_id: Place.model_validate(f.value)
        for f in facts
        if f.kind == "place" and f.status == "verified"
    }
    empty = eligible_window(text, request, content, places, change)
    if empty is None:
        return skip
    left, old, right = empty.left, empty.target, empty.right
    legs = empty.legs()

    def usable(f: EvidenceRecord, leg: RouteLeg, *, late: bool = False) -> bool:
        if f.kind != "route" or f.status != "verified" or f.request_revision != request.revision:
            return False
        route = RouteEstimate.model_validate(f.value)
        limit = old.start if leg == legs[0] else right.start
        return (
            route.confidence == "estimate"
            and route.minutes is not None
            and route.transport == request.transport
            and route.departure == leg.departure
            and (route.departure + timedelta(minutes=route.minutes) > limit) == late
            and route.from_place_id == places[leg.from_evidence_id].place_id
            and route.to_place_id == places[leg.to_evidence_id].place_id
        )

    matches = [[f.evidence_id for f in facts if usable(f, leg)] for leg in legs]
    window = Window(
        left,
        old,
        right,
        change,
        (
            supplied[0] if supplied[0] in matches[0] else None,
            supplied[1] if supplied[1] in matches[1] else None,
        ),
        (next(iter(matches[0]), None), next(iter(matches[1]), None)),
        any(
            not matches[j] and any(usable(f, leg, late=True) for f in facts)
            for j, leg in enumerate(legs)
        ),
        variable=False,  # 此入口已验证仅合成路网。
    )

    async def lookup(selected: tuple[RouteLeg, ...]) -> tuple[UUID | None, ...]:
        if not admit():
            return ()
        records = await planning.routes(
            context, RouteInput(expected_revision=request.revision, legs=selected)
        )
        return tuple(
            f.evidence_id if usable(f, leg) else None
            for f, leg in zip(records, selected, strict=True)
        )

    return await recover(program, window, lookup)
