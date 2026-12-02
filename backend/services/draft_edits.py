"""从用户可见的不可变草稿替换一个地点。路线查询在会话事务外，落库前再次核对源。"""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.catalog import Place
from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal, RouteInput, RouteLeg
from backend.domain.opening_hours import venue_timezone
from backend.domain.plans import (
    DRAFT_TTL,
    EVALUATION_DRAFT_SCOPE,
    AttachSelectedStays,
    PlanDraft,
    ReplaceDraftItem,
    StageInput,
    UpdateItem,
    apply_item_operations,
    differences,
    draft_request_scope,
)
from backend.domain.travel_request import TravelRequest
from backend.persistence import operations, plans, runs
from backend.persistence import travel as requests
from backend.services.common import ServiceError, transaction
from backend.services.planning import PlanningService, apply_selected_hotels, validate_proposal
from backend.services.travel import TravelService, request_from_row, require_revision


async def current_draft(
    db: AsyncSession,
    context: RunContext,
    request: TravelRequest,
    draft_id: UUID,
    version: int | None = None,
) -> PlanDraft:
    row = await plans.draft(db, context.user_id, draft_id)
    if row is None or row.session_id != context.session_id:
        raise ServiceError(404, "blocked", "草稿不存在或不属于当前会话")
    draft = PlanDraft.model_validate(row.payload)
    plan = await plans.for_session(db, context)
    if (
        row.confirmed_version is not None
        or plan is None
        or (version is not None and version != draft.base_version)
        or plan.current_version != draft.base_version
    ):
        raise ServiceError(
            409, "conflict", "草稿基于旧版本，请重新打开最新预览", "plan_version_changed"
        )
    if await plans.successor(db, context, draft):
        raise ServiceError(409, "conflict", "这份草稿已有后续修改，请打开最新预览")
    if datetime.now(UTC) >= draft.expires_at:
        raise ServiceError(409, "conflict", "草稿已过期，请重新生成", "draft_expired")
    require_revision(request, draft.request_revision)
    return draft


async def _edit_preview(
    db: AsyncSession,
    context: RunContext,
    request: TravelRequest,
    change: ReplaceDraftItem | AttachSelectedStays,
    cached: dict[str, object] | None,
) -> PlanDraft:
    visible = await operations.result(db, context.session_id, "visible_draft", str(context.run_id))
    if visible and visible["draft_id"] != str(change.draft_id):
        raise ServiceError(409, "conflict", "请使用本轮页面预览的草稿")
    draft_id = UUID(str(cached["draft_id"])) if cached else change.draft_id
    draft = await current_draft(db, context, request, draft_id, change.base_version)
    if not visible and not cached and await plans.competing_preview(db, context, draft):
        raise ServiceError(409, "conflict", "当前有多份候选草稿，请打开要修改的预览后再试")
    return draft


async def replace_draft_item(
    travel: TravelService,
    context: RunContext,
    change: ReplaceDraftItem,
    before_validate: Callable[[ItineraryProposal], None] | None,
) -> PlanDraft:
    key = operations.key(StageInput(change=change), scope_run_id=context.run_id)

    async def source_or_replay(db: AsyncSession) -> tuple[TravelRequest, PlanDraft, bool]:
        request = request_from_row(await requests.owned_request(db, context))
        require_revision(request, change.expected_revision)
        cached = await operations.result(db, context.session_id, "replace_draft_item", key)
        draft = await _edit_preview(db, context, request, change, cached)
        proposal = draft.content.proposal(request.revision)
        if await apply_selected_hotels(db, context, request, proposal) != proposal:
            raise ServiceError(409, "conflict", "住宿选择已经变化，请先更新草稿")
        if cached:
            # 重新读取当前证据；过期的价格、路线不可因命中幂等记录而被重用。
            origin = await plans.draft(db, context.user_id, change.draft_id)
            if origin is None or origin.session_id != context.session_id:
                raise ServiceError(404, "blocked", "原草稿不存在或不属于当前会话")
            report = await validate_proposal(
                db,
                context,
                request,
                proposal,
                travel.live,
                edit_source=PlanDraft.model_validate(origin.payload).content,
                with_hotel_transfers=draft.content.with_hotel_transfers,
            )
            draft = draft.model_copy(update={"validation": report})
        return request, draft, bool(cached)

    async with transaction(travel.database) as db:
        request, source, replay = await source_or_replay(db)
        if replay:
            return source
        items = source.content.items
        index = next((i for i, item in enumerate(items) if item.item_id == change.item_id), None)
        if index is None:
            raise ServiceError(422, "validation", "预览中找不到此项目，请重新选择", "patch_invalid")
        target = items[index]
        if target.locked:
            raise ServiceError(422, "validation", "请先解锁要替换的项目", "patch_item_locked")
        turn = await runs.owned(db, context.user_id, context.run_id)
        text = turn.user_text or "" if turn and turn.session_id == context.session_id else ""
    # 路线和地点可能需要供应商 I/O，不占有会话写锁。
    original, replacement = await travel.resolve_evidence(
        context, (target.place_evidence_id, change.place_evidence_id)
    )
    if replacement.kind != "place" or replacement.status != "verified":
        raise ServiceError(422, "validation", "新地点需要已核实的地点证据")
    venue = Place.model_validate(replacement.value)
    if "室内" in text and (venue.indoor is not True or not venue.field_sources.get("indoor")):
        raise ServiceError(422, "validation", "请先查到有室内依据的替代地点")
    planning = PlanningService(travel)
    park_id = await planning.unique_park(context, request, items, text)
    if park_id and park_id != target.item_id:
        raise ServiceError(422, "validation", "此项目不是指定时段的公园")
    if original.entity_id == replacement.entity_id:
        raise ServiceError(422, "validation", "替换地点与原地点相同")
    updated = target.proposed().model_copy(
        update={
            "place_evidence_id": replacement.evidence_id,
            "note": None,
            "rain_alternative_place_evidence_id": None,
            "route_evidence_id": None,
        }
    )
    edited = list(
        apply_item_operations(
            items, (UpdateItem(op="update", item_id=target.item_id, item=updated),)
        )
    )
    zone = venue_timezone(venue.city)
    adjacent = [
        i
        for i in (index, index + 1)
        if 0 < i < len(edited)
        and edited[i - 1].start.astimezone(zone).date() == edited[i].start.astimezone(zone).date()
    ]
    if adjacent:
        routes = await planning.routes(
            context,
            RouteInput(
                expected_revision=request.revision,
                legs=tuple(
                    RouteLeg(
                        from_evidence_id=edited[i - 1].place_evidence_id,
                        to_evidence_id=edited[i].place_evidence_id,
                        departure=edited[i - 1].end,
                    )
                    for i in adjacent
                ),
            ),
        )
        for i, route in zip(adjacent, routes, strict=True):
            edited[i] = edited[i].model_copy(update={"route_evidence_id": route.evidence_id})
    content = source.content.model_copy(update={"items": tuple(edited)})
    async with transaction(travel.database) as db:
        request, source, replay = await source_or_replay(db)
        if replay:
            return source
        proposal = content.proposal(request.revision)
        if before_validate:
            before_validate(proposal)
        report = await validate_proposal(
            db,
            context,
            request,
            proposal,
            travel.live,
            edit_source=source.content,
            with_hotel_transfers=content.with_hotel_transfers,
        )
        draft = source.model_copy(
            update={
                "draft_id": uuid4(),
                "source_draft_id": source.draft_id,
                "content": content,
                "changes": differences(source.content, content),
                "hotel_changed": False,
                "validation": report,
                "repairs": (),
                "expires_at": datetime.now(UTC) + DRAFT_TTL,
            }
        )
        await plans.add_draft(db, context, draft)
        operations.save(
            db, context.session_id, "replace_draft_item", key, {"draft_id": str(draft.draft_id)}
        )
        if travel.live and travel.live.evaluation_today is not None:
            operations.save(
                db,
                context.session_id,
                EVALUATION_DRAFT_SCOPE,
                str(draft.draft_id),
                dict(draft_request_scope(request)),
            )
        return draft


async def attach_selected_stays(
    travel: TravelService,
    context: RunContext,
    change: AttachSelectedStays,
    before_validate: Callable[[ItineraryProposal], None] | None,
) -> PlanDraft:
    """一笔事务核对源与用户选择；只变住宿，保留所有活动与中途路线。"""
    async with transaction(travel.database) as db:
        request = request_from_row(await requests.owned_request(db, context))
        require_revision(request, change.expected_revision)
        key = operations.key(StageInput(change=change), scope_run_id=context.run_id)
        cached = await operations.result(db, context.session_id, "attach_selected_stays", key)
        source = await _edit_preview(db, context, request, change, cached)
        unassigned = ItineraryProposal(
            expected_revision=request.revision,
            items=tuple(i.proposed() for i in source.content.items),
        )
        chosen = await apply_selected_hotels(db, context, request, unassigned)
        if not chosen.hotel_stays and chosen.hotel_evidence_id is None:
            raise ServiceError(422, "validation", "请先在酒店卡中为住宿段选好报价")
        if before_validate:
            before_validate(chosen)
        report = await validate_proposal(
            db, context, request, chosen, travel.live, with_hotel_transfers=True
        )
        content = source.content.model_copy(
            update={
                "hotel_stays": chosen.hotel_stays,
                "hotel_evidence_id": chosen.hotel_evidence_id,
                "with_hotel_transfers": True,
            }
        )
        if content == source.content:
            return source.model_copy(update={"validation": report})
        if cached:
            raise ServiceError(409, "conflict", "酒店选择已变化，请重新打开草稿")
        child = source.model_copy(
            update={
                "draft_id": uuid4(),
                "source_draft_id": source.draft_id,
                "content": content,
                "validation": report,
                "changes": (),
                "hotel_changed": True,
                "repairs": (),
                "expires_at": datetime.now(UTC) + DRAFT_TTL,
            }
        )
        await plans.add_draft(db, context, child)
        operations.save(
            db, context.session_id, "attach_selected_stays", key, {"draft_id": str(child.draft_id)}
        )
        return child
