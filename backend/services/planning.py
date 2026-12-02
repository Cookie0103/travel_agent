"""规划用例：解析本人当前证据、发布估算路段、调用纯校验器；不实现模型修复循环。"""

from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from backend.adapters.live_data import LiveData
from backend.adapters.open_meteo import cached_rain
from backend.domain.catalog import Place
from backend.domain.evidence import EvidenceRecord, evidence_conditions
from backend.domain.execution import RunContext
from backend.domain.hotels import HotelOffer
from backend.domain.itinerary import (
    ItineraryProposal,
    RouteInput,
    ValidationCheck,
    ValidationReport,
)
from backend.domain.itinerary_revision import (
    edit_scope_check,
    limited_edit_target,
    requested_park_day,
    scope_window,
)
from backend.domain.plans import DRAFT_TTL, PlanContent, PlanDraft, PlanItem
from backend.domain.schedule_rules import required_places
from backend.domain.travel_request import TravelRequest, same_city, trip_segments
from backend.domain.validator import (
    HOTEL_CONDITIONS_REASON,
    HOTEL_EXPIRED_REASON,
    validate_itinerary,
)
from backend.persistence import memory, operations, plans, runs
from backend.persistence import travel as requests
from backend.persistence.catalog import load_catalog
from backend.persistence.models import TaskRunRow
from backend.profile import current
from backend.providers.routes_fixture import RouteRate, estimate, load_routes
from backend.services.common import ServiceError, transaction
from backend.services.conversation import chosen_hotel_stays, selected_hotel_stays
from backend.services.hotel_transfers import hotel_transfers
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

    async def unique_park(
        self,
        context: RunContext,
        request: TravelRequest,
        items: tuple[PlanItem, ...],
        text: str,
    ) -> UUID | None:
        day = requested_park_day(text)
        if not day:
            return None
        window = scope_window(day, request)
        if not window:
            raise ServiceError(422, "validation", "请确认公园所在的日期与时段")
        in_window = [
            item
            for item in items
            if window[0] <= item.start + (item.end - item.start) / 2 < window[1]
        ]
        park_ids: set[UUID] = set()
        for offset in range(0, len(in_window), 50):
            refs = tuple(
                dict.fromkeys(item.place_evidence_id for item in in_window[offset : offset + 50])
            )
            records = await self.travel.resolve_evidence(context, refs)
            park_ids.update(
                r.evidence_id
                for r in records
                if r.kind == "place"
                and r.status == "verified"
                and Place.model_validate(r.value).category in {"park", "national_park", "garden"}
            )
        targets = [item.item_id for item in in_window if item.place_evidence_id in park_ids]
        if len(targets) != 1:
            raise ServiceError(
                422, "validation", "请确认这个时段要替换的是哪一个公园，再按项目修改"
            )
        return targets[0]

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
        synthetic = bool(records) and all(r.data_mode == "synthetic" for r in records)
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
                    if synthetic or live and live.data_mode == "synthetic"
                    else "google_routes"
                    if live
                    else "self-authored-route-table",
                    source_ref="synthetic:routes"
                    if synthetic or live and live.data_mode == "synthetic"
                    else "https://maps.google.com/"
                    if live
                    else "fixture:kyoto-routes-v1",
                    content_version=now.isoformat() if live else version,
                    retrieved_at=now,
                    valid_until=now + timedelta(minutes=current().evidence_ttl_minutes),
                    data_mode=live.data_mode if live else "synthetic" if synthetic else "fixture",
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
    before: PlanContent | None = None,
) -> ValidationCheck | None:
    source = await limited_edit_source(db, context)
    if source is None:
        return None
    if before is None:
        plan = await plans.for_session(db, context)
        visible = await operations.result(
            db, context.session_id, "visible_draft", str(context.run_id)
        )
        if visible:
            draft = await plans.draft(db, context.user_id, UUID(str(visible["draft_id"])))
        else:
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
    historical = await requests.find_evidence(db, context, previous.evidence_ids())
    compared = (*map(requests.evidence_from_row, historical), *records)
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


async def validate_proposal(
    db: AsyncSession,
    context: RunContext,
    request: TravelRequest,
    proposal: ItineraryProposal,
    live: LiveData | None = None,
    *,
    edit_source: PlanContent | None = None,
    with_hotel_transfers: bool = False,
) -> ValidationReport:
    require_revision(request, proposal.expected_revision)
    ids = proposal.evidence_ids()
    resolved: list[EvidenceRecord] = []
    now = datetime.now(UTC)
    # 行程可含200项与相邻路线；复用单次50条读取保护，在同一确认事务内全部校验。
    for offset in range(0, len(ids), 50):
        resolved.extend(await resolve_records(db, context, request, ids[offset : offset + 50], now))
    records = tuple(resolved)
    records = await hydrate_records(records, live)
    try:
        defaults = await memory.session_defaults(db, context.user_id, context.session_id, request)
        report = validate_itinerary(
            defaults.schedule(request),
            proposal,
            records,
            datetime.now(UTC),
            transport_default=defaults.transport,
            place_catalog=await _place_catalog(db, request, live),
            weather=await cached_rain(
                db,
                request,
                now,
                live.evaluation_today,
                evaluation_calendar=live.evaluation_weather_calendar,
            )
            if live is not None
            else None,
        )
        if with_hotel_transfers:
            routing = (
                request
                if request.transport or not defaults.transport
                else request.model_copy(update={"transport": defaults.transport})
            )
            route_estimate = None
            if routing.transport and any(r.provider == "fictional-hotels" for r in records):
                try:
                    rates, _ = load_routes()
                except (OSError, ValueError):
                    rates = ()  # 仍展示待核实的真实端点。
                route_estimate = partial(estimate, rates, routing)
            report = hotel_transfers(report, routing, proposal, records, route_estimate)
        check = await _revision_check(db, context, request, proposal, records, edit_source)
        if check is None:
            return report
        status = report.status
        if check.status == "conflict":
            status = "conflict"
        elif check.status == "unknown" and status == "complete":
            status = "partial"
        return report.model_copy(update={"status": status, "checks": (*report.checks, check)})
    except ValueError as error:
        # 校验器的ValueError是固定中文文案(无插值)，可整体作reason；pydantic错误含输入值，只记类名。
        reason = str(error) if type(error) is ValueError else "evidence_model_invalid"
        message = "行程引用的证据类型、条件或内容不一致"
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
