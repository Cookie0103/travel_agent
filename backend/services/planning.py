"""规划用例：解析本人当前证据、发布估算路段、调用纯校验器；不实现模型修复循环。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from backend.adapters.live_data import LiveData
from backend.adapters.open_meteo import cached_rain
from backend.domain.catalog import Place
from backend.domain.draft_edits import check_edit_goal, edit_goal
from backend.domain.evidence import EvidenceRecord, evidence_conditions
from backend.domain.execution import RunContext
from backend.domain.hotels import HotelOffer
from backend.domain.itinerary import (
    ItineraryProposal,
    RouteInput,
    ValidationCheck,
    ValidationReport,
)
from backend.domain.itinerary_revision import edit_scope_check, limited_edit_target
from backend.domain.plans import DRAFT_TTL, PlanDraft
from backend.domain.schedule_rules import required_places
from backend.domain.session_preferences import SessionDefaults
from backend.domain.travel_request import TravelRequest, same_city, trip_segments
from backend.domain.validator import (
    HOTEL_CONDITIONS_REASON,
    HOTEL_EXPIRED_REASON,
    validate_itinerary,
)
from backend.domain.weather_rules import RainForecast
from backend.persistence import memory, plans, runs
from backend.persistence import travel as requests
from backend.persistence.catalog import load_catalog
from backend.persistence.models import TaskRunRow
from backend.profile import current
from backend.providers.routes_fixture import RouteRate, estimate, load_routes
from backend.services.common import ServiceError, transaction
from backend.services.conversation import chosen_hotel_stays, selected_hotel_stays
from backend.services.travel import (
    TravelService,
    hydrate_records,
    request_from_row,
    require_revision,
    resolve_records,
)

PLACE_REF_REASON = "地点引用必须是place证据"
HOTEL_REF_REASON = "酒店引用必须是hotel_offer证据"
HOTEL_REMEDY = {HOTEL_CONDITIONS_REASON, HOTEL_EXPIRED_REASON}  # 固定文案自带补救指引


class PlanningService:
    def __init__(self, travel: TravelService) -> None:
        self.travel = travel

    async def current(self, context: RunContext, revision: int) -> TravelRequest:
        request = await self.travel.read_request(context)
        require_revision(request, revision)
        return request

    async def routes(
        self, context: RunContext, arguments: RouteInput
    ) -> tuple[EvidenceRecord, ...]:
        request = await self.current(context, arguments.expected_revision)
        async with transaction(self.travel.database) as db:
            default = await memory.transport_default(db, context.user_id, context.session_id)
        # 本次没写交通时用已确认的交通偏好估算；证据conditions仍按原request(不冒充本次用户所说)。
        routing = (
            request
            if request.transport is not None or default is None
            else request.model_copy(update={"transport": default[0]})
        )
        if routing.transport is None:
            raise ServiceError(
                422,
                "validation",
                "缺少交通方式：请先确认步行、公共交通或出租车，再查询路线",
                "route_missing_transport",
            )
        ids = tuple(
            dict.fromkeys(
                id for leg in arguments.legs for id in (leg.from_evidence_id, leg.to_evidence_id)
            )
        )
        records = await self.travel.resolve_evidence(context, ids)
        if any(record.kind != "place" or record.status != "verified" for record in records):
            raise ServiceError(
                422, "validation", "起终点必须是有来源的当前place证据", "route_endpoint_not_place"
            )
        places = {record.evidence_id: record.entity_id for record in records}
        live = self.travel.live
        rates: tuple[RouteRate, ...] = ()
        version = ""
        if not live:
            try:
                rates, version = load_routes()
            except (OSError, ValueError):
                raise ServiceError(503, "unavailable", "自制路段表暂不可用") from None
        elif not live.google:
            raise ServiceError(503, "unavailable", "未配置 GOOGLE_MAPS_API_KEY")
        now = datetime.now(UTC)
        results = []
        for leg in arguments.legs:
            route = (
                await live.google.route(
                    Place.model_validate(
                        next(
                            record.value
                            for record in records
                            if record.evidence_id == leg.from_evidence_id
                        )
                    ),
                    Place.model_validate(
                        next(
                            record.value
                            for record in records
                            if record.evidence_id == leg.to_evidence_id
                        )
                    ),
                    routing.transport,
                    leg.departure,
                    (request.adults or 1) + len(request.child_ages or ()),
                )
                if live and live.google
                else estimate(
                    rates,
                    routing,
                    places[leg.from_evidence_id],
                    places[leg.to_evidence_id],
                    leg.departure,
                )
            )
            results.append(
                EvidenceRecord(
                    entity_id=str(route.route_id),
                    field_path="route",
                    value=route.model_dump(mode="json"),
                    kind="route",
                    request_revision=request.revision,
                    conditions=evidence_conditions(request, "route"),
                    provider="synthetic"
                    if live and live.data_mode == "synthetic"
                    else "google_routes"
                    if live
                    else "self-authored-route-table",
                    source_ref="synthetic:routes"
                    if live and live.data_mode == "synthetic"
                    else "https://maps.google.com/"
                    if live
                    else "fixture:kyoto-routes-v1",
                    content_version=now.isoformat() if live else version,
                    retrieved_at=now,
                    valid_until=now + timedelta(minutes=current().evidence_ttl_minutes),
                    data_mode=live.data_mode if live else "fixture",
                )
            )
        await self.travel.record_evidence(context, results)
        return tuple(results)

    async def validate(self, context: RunContext, proposal: ItineraryProposal) -> ValidationReport:
        async with transaction(self.travel.database) as db:
            request = request_from_row(await requests.owned_request(db, context))
            proposal = await apply_selected_hotels(db, context, request, proposal)
            return await validate_proposal(db, context, request, proposal, self.travel.live)


async def limited_edit_source(db: AsyncSession, context: RunContext) -> TaskRunRow | None:
    source = await runs.owned(db, context.user_id, context.run_id)
    if (
        source
        and source.session_id == context.session_id
        and limited_edit_target(source.user_text or "")
    ):
        return source
    return None


async def _revision_check(
    db: AsyncSession,
    context: RunContext,
    request: TravelRequest,
    proposal: ItineraryProposal,
    records: tuple[EvidenceRecord, ...],
    live: LiveData | None,
    report: ValidationReport,
) -> ValidationCheck | None:
    source = await limited_edit_source(db, context)
    if source is None:
        return None
    plan = await plans.for_session(db, context)
    draft = await plans.latest_draft(
        db,
        context,
        expires_before=source.created_at + DRAFT_TTL,
        base_version=plan.current_version if plan else 0,
    )
    if draft:
        before = PlanDraft.model_validate(draft.payload).content
    elif plan and (saved := await plans.version(db, plan)):
        before = saved.content
    else:
        return ValidationCheck(
            subject="revision",
            status="unknown",
            code="edit_scope",
            message="没有前一版同会话的草稿或行程，暂无法核对修改范围。",
        )
    previous = before.proposal(request.revision)
    goal = (
        edit_goal(source.user_text or "") if draft and not draft.payload["base_version"] else None
    )
    if not goal:
        historical = await requests.find_evidence(db, context, previous.evidence_ids())
        compared = (*map(requests.evidence_from_row, historical), *records)
    else:
        compared = records
        # 真实地图历史记录只存 ID。只回查本次删除/替换掉的旧地点，不能借此使用过期事实。
        current_ids = {record.evidence_id for record in records}
        removed = {item.place_evidence_id for item in previous.items} - current_ids
        if len(removed) > 1:
            return ValidationCheck(
                subject="revision",
                status="conflict",
                code="edit_scope",
                message="只能修改一个项目，请保留其他项目及其证据。",
            )
        if removed:
            old = await resolve_records(db, context, request, tuple(removed), datetime.now(UTC))
            compared = (*compared, *await hydrate_records(old, live))
    place_ids = {}
    places = {}
    hotels = {}
    for record in compared:
        if record.kind == "place" and record.status == "verified":
            place_ids[record.evidence_id] = record.entity_id
            # Google 的历史持久记录只有 ID 与城市；当前证据已按原路径水合。
            if isinstance(record.value, dict) and "name" in record.value:
                places[record.evidence_id] = Place.model_validate(record.value)
        if record.kind == "hotel_offer" and record.status == "verified":
            offer = HotelOffer.model_validate(record.value)
            hotels[record.evidence_id] = (offer.hotel_id, offer.room_type)
    if goal:
        return check_edit_goal(goal, request, previous, proposal, places, report.checks)
    return edit_scope_check(
        source.user_text or "",
        request,
        previous,
        proposal,
        places,
        historical_places=place_ids,
        hotels=hotels,
    )


async def _place_catalog(
    db: AsyncSession, request: TravelRequest, live: LiveData | None
) -> tuple[tuple[str, ...], ...]:
    if not any(required_places(text) for text in request.hard_constraints):
        return ()
    cities = tuple(segment.city for segment in trip_segments(request))
    if not cities and request.city:
        cities = (request.city,)
    if live and live.evaluation_place_names:
        names = live.evaluation_place_names
    else:
        catalog = await load_catalog(db)
        places = [Place.model_validate(row) for row in catalog["places"]]
        if live and live.google:
            places.extend(live.google.places.values())
        names = tuple((place.city, (place.name, *place.aliases)) for place in places)
    return tuple(
        aliases
        for city, aliases in names
        if not cities or any(same_city(city, candidate) for candidate in cities)
    )


@dataclass(frozen=True)
class ValidationConditions:
    defaults: SessionDefaults
    place_catalog: tuple[tuple[str, ...], ...]
    weather: RainForecast | None


async def validation_conditions(
    db: AsyncSession, context: RunContext, request: TravelRequest, live: LiveData | None
) -> ValidationConditions:
    return ValidationConditions(
        await memory.session_defaults(db, context.user_id, context.session_id, request),
        await _place_catalog(db, request, live),
        await cached_rain(
            db,
            request,
            datetime.now(UTC),
            live.evaluation_today,
            evaluation_calendar=live.evaluation_weather_calendar,
        )
        if live is not None
        else None,
    )


@dataclass(frozen=True)
class ValidatedProposal:
    context: RunContext
    proposal: ItineraryProposal
    records: dict[UUID, EvidenceRecord]
    conditions: ValidationConditions
    valid_until: datetime
    limited_edit: bool
    report: ValidationReport


def missing_reference_hint(proposal: ItineraryProposal, missing: set[UUID]) -> str:
    """只指出本次提交中的引用位置，禁止猜测替代 UUID 或泄露其他会话信息。"""
    paths: list[str] = []
    sources: list[str] = []

    def mark(ref: UUID | None, path: str, source: str) -> None:
        if ref in missing:
            paths.append(path)
            if source not in sources:
                sources.append(source)

    for i, item in enumerate(proposal.items):
        mark(item.place_evidence_id, f"items[{i}].place_evidence_id", "search_places")
        mark(item.route_evidence_id, f"items[{i}].route_evidence_id", "estimate_routes")
        mark(
            item.rain_alternative_place_evidence_id,
            f"items[{i}].rain_alternative_place_evidence_id",
            "search_places",
        )
        for j, cite in enumerate(item.interest_citations):
            mark(
                cite.article_evidence_id,
                f"items[{i}].interest_citations[{j}].article_evidence_id",
                "search_content",
            )
    mark(proposal.hotel_evidence_id, "hotel_evidence_id", "已选酒店或酒店报价")
    for i, stay in enumerate(proposal.hotel_stays):
        mark(stay.hotel_evidence_id, f"hotel_stays[{i}].hotel_evidence_id", "已选酒店或酒店报价")
    if not paths:
        return ""
    shown = "、".join(paths[:4]) + (f"等{len(paths)}处" if len(paths) > 4 else "")
    return (
        f"。本批缺失引用（下标从0开始）：{shown}。"
        f"先从{'、'.join(sources)}结果核对 evidence_id，缺少时才查询。保留已选酒店，不猜测ID。"
    )


async def validate_proposal(
    db: AsyncSession,
    context: RunContext,
    request: TravelRequest,
    proposal: ItineraryProposal,
    live: LiveData | None = None,
    *,
    on_validated: Callable[[ValidatedProposal], None] | None = None,
) -> ValidationReport:
    require_revision(request, proposal.expected_revision)
    ids = proposal.evidence_ids()
    resolved: list[EvidenceRecord] = []
    now = datetime.now(UTC)
    # 行程可含200项与相邻路线；复用单次50条读取保护，在同一确认事务内全部校验。
    for offset in range(0, len(ids), 50):
        resolved.extend(
            await resolve_records(
                db,
                context,
                request,
                ids[offset : offset + 50],
                now,
                missing_hint=lambda missing: missing_reference_hint(proposal, missing),
            )
        )
    records = tuple(resolved)
    records = await hydrate_records(records, live)
    try:
        conditions = await validation_conditions(db, context, request, live)
        report = validate_itinerary(
            conditions.defaults.schedule(request),
            proposal,
            records,
            datetime.now(UTC),
            transport_default=conditions.defaults.transport,
            place_catalog=conditions.place_catalog,
            weather=conditions.weather,
        )
        check = await _revision_check(db, context, request, proposal, records, live, report)
        if check is not None:
            status = report.status
            if check.status == "conflict":
                status = "conflict"
            elif check.status == "unknown" and status == "complete":
                status = "partial"
            report = report.model_copy(update={"status": status, "checks": (*report.checks, check)})
        if on_validated is not None:
            # 局部改程依赖历史基线，展示时沿原 run 复核。报价可早于证据本身过期。
            deadlines = [record.valid_until for record in (*resolved, *records)]
            deadlines.extend(
                HotelOffer.model_validate(record.value).expires_at
                for record in records
                if report.status != "conflict"
                and record.kind == "hotel_offer"
                and record.status == "verified"
            )
            on_validated(
                ValidatedProposal(
                    context,
                    proposal,
                    {r.evidence_id: r for r in records},
                    conditions,
                    min(deadlines),
                    check is not None,
                    report,
                )
            )
        return report
    except ValueError as error:
        # 校验器的ValueError是固定中文文案(无插值)，可整体作reason；pydantic错误含输入值，只记类名。
        reason = str(error) if type(error) is ValueError else "evidence_model_invalid"
        message = "行程引用的证据类型、条件或内容不一致"
        if reason.startswith("选点引文"):
            message = reason
        if reason in HOTEL_REMEDY:
            message += "。" + reason
        if reason == PLACE_REF_REASON:
            by_id = {record.evidence_id: record.kind for record in records}
            kinds = sorted(
                {by_id.get(item.place_evidence_id, "unknown") for item in proposal.items}
                - {"place"}
            )
            reason += ":place_ref_kind=" + ",".join(kinds)
            message += (
                "。place_evidence_id只能用search_places/get_place_facts返回的地点证据；"
                "酒店报价证据只能填hotel_evidence_id"
            )
        if reason == HOTEL_REF_REASON:
            by_id = {record.evidence_id: record.kind for record in records}
            kind = (
                by_id.get(proposal.hotel_evidence_id, "unknown")
                if proposal.hotel_evidence_id
                else "unknown"
            )
            reason += ":hotel_ref_kind=" + kind
            message += (
                "。hotel_evidence_id只能填search_hotel_offers返回的酒店卡片的evidence_id"
                "（不是offer_id，也不是地点证据）；没有酒店卡片证据就省略hotel_evidence_id"
            )
        raise ServiceError(422, "validation", message, "validator:" + reason) from None


async def apply_selected_hotels(
    db: AsyncSession, context: RunContext, request: TravelRequest, proposal: ItineraryProposal
) -> ItineraryProposal:
    """只补齐用户已核对的选择；不同/明确清除的住宿要求模型修正，校验不降级。

    单城市就是一个住宿段：选择也强制，proposal可用hotel_evidence_id或hotel_stays引用同一报价。
    """
    row = await requests.owned_request(db, context)
    assert row is not None
    plan = await plans.for_session(db, context)
    selected = (
        selected_hotel_stays(row, context, request.revision)
        if plan and plan.current_version
        else chosen_hotel_stays(row, context, request)
    )
    if not selected:
        return proposal
    single = not request.segments
    if proposal.hotel_stays:
        if tuple(sorted(proposal.hotel_stays, key=lambda stay: stay.check_in)) == selected:
            return proposal
    elif single and proposal.hotel_evidence_id is not None:
        if proposal.hotel_evidence_id == selected[0].hotel_evidence_id:
            return proposal
    elif "hotel_stays" not in proposal.model_fields_set and proposal.hotel_evidence_id is None:
        if single:
            return proposal.model_copy(update={"hotel_evidence_id": selected[0].hotel_evidence_id})
        return proposal.model_copy(update={"hotel_stays": selected, "hotel_evidence_id": None})
    raise ServiceError(
        422,
        "validation",
        "用户已选择各住宿段酒店，请采用selected_hotel_stays中的完整引用，不更换或清除",
    )
