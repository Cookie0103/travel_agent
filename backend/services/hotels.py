"""酒店查询/刷新/补卡用例；不可变报价保存在已有Evidence，避免重复事实表。"""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.evidence import EvidenceRecord, evidence_conditions
from backend.domain.execution import RunContext
from backend.domain.external_data import ExternalDataError, external_code
from backend.domain.hotel_details import HotelDisplayDetails, StoredHotelDetails
from backend.domain.hotel_flow import lodging_segments
from backend.domain.hotel_ranking import (
    Priority,
    display_order,
    explicit_priority,
    station_walk_minutes,
    upgrade_room,
    wants_upgrade,
)
from backend.domain.hotel_recovery import (
    HotelSearchDiagnostics,
    budget_price,
    evaluate,
    nightly_upper,
)
from backend.domain.hotel_selection import hotel_rate_indices
from backend.domain.hotels import HotelOffer, compare, quote
from backend.domain.itinerary import HotelStay
from backend.domain.room_preferences import room_assessment, room_order, room_preferences_question
from backend.domain.travel_request import (
    TravelRequest,
    budget_scope,
    hotel_search_location_required,
    lodging_budget_relation,
    same_city,
    segment_request,
    trip_segments,
)
from backend.persistence.models import TaskRunRow
from backend.persistence.travel import (
    entity_evidence,
    evidence_from_row,
    find_evidence,
    hotel_offer_elsewhere,
)
from backend.providers.hotel_fixture import load_rates
from backend.services.choices import ChoiceCard, ChoiceService
from backend.services.common import ServiceError, transaction
from backend.services.travel import TravelService, require_revision, resolve_records


class HotelService:
    def __init__(self, travel: TravelService) -> None:
        self.travel = travel

    async def _request(self, context: RunContext, revision: int) -> TravelRequest:
        request = await self.travel.read_request(context)
        require_revision(request, revision)
        relation = lodging_budget_relation(request)
        if relation.status == "conflict":
            raise ServiceError(409, "conflict", relation.message, "lodging_budget_conflict")
        if missing := request.hotel_requirements():
            raise ServiceError(
                422,
                "validation",
                "缺少：" + ", ".join(missing) + "。请先用update_travel_request记录对话里"
                "已给出的值；对话没有给出就向用户提问；不要在条件不变时重复调用本工具。",
                "hotel_missing_fields",
                missing,
            )
        return request

    def _segment_request(self, request: TravelRequest, arrive: date | None) -> TravelRequest:
        if not request.segments and arrive is None:
            return request
        if arrive is None:
            raise ServiceError(
                422, "validation", "多城市酒店查询必须提供segment_arrive，选择有住宿的城市段。"
            )
        segment = next((s for s in trip_segments(request) if s.arrive == arrive), None)
        if segment is None or segment.depart == segment.arrive:
            raise ServiceError(422, "validation", "segment_arrive必须对应当前有住宿的城市段。")
        return segment_request(request, segment)

    async def search(
        self,
        context: RunContext,
        revision: int,
        hotel_id: str | None = None,
        limit: int = 5,
        *,
        segment_arrive: date | None = None,
    ) -> tuple[EvidenceRecord, ...]:
        request = await self._request(context, revision)
        return await self._quote(
            context, request, hotel_id=hotel_id, limit=limit, segment_arrive=segment_arrive
        )

    async def refresh(
        self, context: RunContext, revision: int, offer_id: UUID
    ) -> tuple[EvidenceRecord, ...]:
        # 只允许刷新本人查到过的实体；旧证据仅定位rate，不沿用旧价格/入住条件。
        old = (await self.known_quotes(context, (offer_id,)))[0]
        offer = HotelOffer.model_validate(old.value)
        request = await self._request(context, revision)
        arrive = None
        if request.segments:
            arrive = offer.request.start_date
            selected = self._segment_request(request, arrive)
            if not same_city(selected.city or "", offer.request.city or ""):
                raise ServiceError(422, "validation", "原报价住宿段已不存在，请重新按段查询酒店。")
        return await self._quote(
            context, request, rate_id=offer.rate_id, limit=1, segment_arrive=arrive
        )

    async def search_result(
        self,
        context: RunContext,
        revision: int,
        hotel_id: str | None = None,
        limit: int = 5,
        *,
        segment_arrive: date | None = None,
    ) -> tuple[tuple[EvidenceRecord, ...], HotelSearchDiagnostics, ChoiceCard | None]:
        request = await self._request(context, revision)
        diagnosis = HotelSearchDiagnostics()
        records = await self._quote(
            context,
            request,
            hotel_id=hotel_id,
            limit=limit,
            segment_arrive=segment_arrive,
            diagnosis=diagnosis,
        )
        card = (
            await ChoiceService(self.travel).propose_budget(
                context,
                request,
                diagnosis,
                segment_arrive=next(
                    (
                        s.arrive
                        for s in request.segments or ()
                        if s.arrive == segment_arrive and s.lodging_budget
                    ),
                    None,
                ),
                expires_at=min((r.valid_until for r in records if r.valid_until), default=None),
            )
            if diagnosis.tier is not None
            else None
        )
        return records, diagnosis, card

    async def _quote(
        self,
        context: RunContext,
        request: TravelRequest,
        *,
        hotel_id: str | None = None,
        rate_id: str | None = None,
        limit: int,
        segment_arrive: date | None = None,
        diagnosis: HotelSearchDiagnostics | None = None,
    ) -> tuple[EvidenceRecord, ...]:
        budget_nights = None
        if request.segments:
            assert request.start_date and request.end_date
            budget_nights = (request.end_date - request.start_date).days
        original = request
        request = self._segment_request(request, segment_arrive)
        segment = next((s for s in original.segments or () if s.arrive == segment_arrive), None)
        scope = budget_scope(original, segment) if segment else request
        if question := room_preferences_question(request):
            raise ServiceError(422, "validation", question, "hotel_room_preferences_missing")
        if live := self.travel.live:
            if hotel_search_location_required(request):
                raise ServiceError(
                    422,
                    "validation",
                    "目的地范围较大，请在对话中指定具体住宿城市或地点；原目的地和住宿条件已保留。",
                    "hotel_search_location_required",
                )
            if not live.google or not live.rakuten:
                raise ServiceError(
                    503,
                    "unavailable",
                    "乐天酒店查询暂不可用：数据API配置缺失",
                    "hotel_api_unconfigured",
                )
            assert request.city
            try:
                point = await live.google.geocode(request.hotel_search_location or request.city)
                if diagnosis is not None and nightly_upper(scope) is not None:
                    offers = await live.rakuten.search_diagnosed(
                        request,
                        point,
                        hotel_id=hotel_id,
                        rate_id=rate_id,
                        limit=limit,
                        budget_nights=budget_nights,
                        diagnosis=diagnosis,
                        budget_request=scope,
                        rescue_segments=len(
                            [s for s in trip_segments(original) if s.depart > s.arrive]
                        ),
                    )
                else:
                    offers = await live.rakuten.search(
                        request,
                        point,
                        hotel_id=hotel_id,
                        rate_id=rate_id,
                        limit=limit,
                        budget_nights=budget_nights,
                    )
                    if diagnosis is not None:
                        evaluate(offers, scope, diagnosis, limit=limit)
            except ExternalDataError as error:
                raise ServiceError(
                    422 if external_code(error.info) == "validation" else 503,
                    external_code(error.info),
                    "乐天酒店查询暂不可用：" + str(error),
                    "hotel_external_validation"
                    if error.validation
                    else "hotel_external_unavailable",
                    external=error.info,
                ) from None
            records = [
                EvidenceRecord(
                    entity_id=str(offer.offer_id),
                    field_path="hotel_offer",
                    value=offer.model_dump(mode="json"),
                    display_details=offer.display_details,
                    kind="hotel_offer",
                    request_revision=request.revision,
                    conditions=evidence_conditions(request, "hotel_offer"),
                    provider="synthetic" if offer.data_mode == "synthetic" else "rakuten_travel",
                    source_ref=f"synthetic:hotel/{offer.rate_id}"
                    if offer.data_mode == "synthetic"
                    else offer.booking_url,
                    content_version=offer.quoted_at.isoformat(),
                    retrieved_at=offer.quoted_at,
                    valid_until=offer.expires_at,
                    data_mode=offer.data_mode,
                )
                for offer in offers
            ]
            if records:
                await self.travel.record_evidence(context, records)
            return tuple(records)
        try:
            rates, version = load_rates()
        except (OSError, ValueError):
            raise ServiceError(503, "unavailable", "模拟酒店目录暂不可用") from None
        records = []
        rate_keys: list[tuple[str, str]] = []
        for rate in rates:
            if (hotel_id and rate.hotel_id != hotel_id) or (rate_id and rate.rate_id != rate_id):
                continue
            offer = quote(rate, request, datetime.now(UTC))
            if offer is None:
                continue
            rate_keys.append((offer.hotel_id, offer.rate_id))
            records.append(
                EvidenceRecord(
                    entity_id=str(offer.offer_id),
                    field_path="hotel_offer",
                    value=offer.model_dump(mode="json"),
                    kind="hotel_offer",
                    request_revision=request.revision,
                    conditions=evidence_conditions(request, "hotel_offer"),
                    display_details=offer.display_details,
                    provider="fictional-hotels",
                    source_ref="fixture:kyoto-hotels-v1/" + rate.rate_id,
                    content_version=version,
                    retrieved_at=offer.quoted_at,
                    valid_until=offer.expires_at,
                    data_mode="fixture",
                )
            )
        ordered = room_order(
            [HotelOffer.model_validate(record.value).room_type for record in records], request
        )
        if wants_upgrade(request.soft_constraints):
            ordered = tuple(
                sorted(
                    ordered,
                    key=lambda i: (
                        not upgrade_room(HotelOffer.model_validate(records[i].value).room_type)
                    ),
                )
            )
        records = [records[index] for index in ordered]
        rate_keys = [rate_keys[index] for index in ordered]
        if diagnosis is not None:
            diagnosis.upstream_count = len(records)
            offers = tuple(offer_from_record(r) for r in records)
            diagnosis.dropped_room = sum(
                room_assessment(o.room_type, request).room_preference_mismatch for o in offers
            )
            diagnosis.dropped_unknown_price = sum(o.total is None for o in offers)
            offers = tuple(
                o
                for o in offers
                if not room_assessment(o.room_type, request).room_preference_mismatch
            )
            if nightly_upper(scope) is not None:
                diagnosis.steps.append("price_sorted_fixture")
                best: dict[str, HotelOffer] = {}
                for offer in offers:
                    old = best.get(offer.hotel_id)
                    if old is None or (budget_price(offer, scope) or Decimal("Infinity")) < (
                        budget_price(old, scope) or Decimal("Infinity")
                    ):
                        best[offer.hotel_id] = offer
                offers = tuple(best.values())
                shown = limit
            else:
                offers = tuple(
                    offers[i]
                    for i in hotel_rate_indices([(o.hotel_id, o.rate_id) for o in offers], limit)
                )
                shown = len(offers)
            chosen = evaluate(offers, scope, diagnosis, limit=shown)
            by_offer = {UUID(r.entity_id): r for r in records}
            records = [
                by_offer[o.offer_id].model_copy(
                    update={
                        "display_details": (o.display_details or StoredHotelDetails()).model_copy(
                            update={"search_diagnostics": diagnosis}
                        )
                    }
                )
                for o in chosen
            ]
        else:
            records = [records[index] for index in hotel_rate_indices(rate_keys, limit)]
        if records:
            await self.travel.record_evidence(context, records)
        return tuple(records)

    async def known_quotes(
        self, context: RunContext, ids: tuple[UUID, ...]
    ) -> tuple[EvidenceRecord, ...]:
        wanted = tuple(str(id) for id in ids)
        async with transaction(self.travel.database) as db:
            rows = await entity_evidence(db, context, "hotel_offer", wanted)
            by_offer = {row.payload["entity_id"]: row for row in rows}
            # 卡片同时含offer_id与evidence_id，模型常把后者当offer_id传入；同会话内按证据ID也认。
            missing = [id for id in ids if str(id) not in by_offer]
            by_evidence = {
                row.id: row
                for row in await find_evidence(db, context, missing)
                if row.kind == "hotel_offer"
            }
            if any(id not in by_evidence for id in missing):
                other = await hotel_offer_elsewhere(db, wanted)
                raise ServiceError(
                    404,
                    "blocked",
                    "报价ID不存在或不属于此会话",
                    "offer_other_session" if other else "offer_unknown_id",
                )
        picked = [by_offer[str(id)] if str(id) in by_offer else by_evidence[id] for id in ids]
        records = {row.id: evidence_from_row(row) for row in picked}  # 同一报价的两种ID合并
        return tuple(records.values())

    async def present(
        self, context: RunContext, revision: int, ids: tuple[UUID, ...]
    ) -> dict[str, object]:
        request = await self._request(context, revision)
        if not request.segments and len(ids) > 6:
            raise ServiceError(422, "validation", "单城市酒店展示最多6个报价")
        known = await self.known_quotes(context, ids)
        records = await self.travel.resolve_evidence(
            context, tuple(record.evidence_id for record in known)
        )
        request = await self._request(context, revision)
        offers = tuple(HotelOffer.model_validate(record.value) for record in records)
        # 只读同一用户、同一会话的原话；新提出的条件优先于旧条件。
        async with transaction(self.travel.database) as db:
            statements = await db.scalars(
                select(TaskRunRow.user_text)
                .where(
                    TaskRunRow.user_id == context.user_id,
                    TaskRunRow.session_id == context.session_id,
                    TaskRunRow.user_text.is_not(None),
                    TaskRunRow.created_at
                    <= select(TaskRunRow.created_at)
                    .where(
                        TaskRunRow.id == context.run_id,
                        TaskRunRow.user_id == context.user_id,
                        TaskRunRow.session_id == context.session_id,
                    )
                    .scalar_subquery(),
                )
                .order_by(TaskRunRow.created_at.desc(), TaskRunRow.id.desc())
            )
            priority = explicit_priority(
                [
                    *(text for text in statements if text),
                    *request.hard_constraints,
                    *request.soft_constraints,
                ]
            )
        presented = ordered_presentation(cards(records, request), request, priority)
        return {
            "component": "hotel_comparison",
            "cards": presented,
            **search_summary(records, None if request.segments else request),
            **(
                {"segments": segment_presentations(records, request)}
                if lodging_segments(request)
                else {}
            ),
            "comparison": {
                **compare(offers, datetime.now(UTC)),
                "budget_relation": lodging_budget_relation(request).model_dump(mode="json"),
                "room_preferences_question": room_preferences_question(request),
            },
        }


HOTEL_CARD_FIELDS = set(HotelDisplayDetails.model_fields)


def search_summary(
    records: tuple[EvidenceRecord, ...], budget: TravelRequest | None
) -> dict[str, object]:
    """同一次搜索的总数与“查看更多”入口提到展示顶层；旧证据没有这些字段时省略。"""
    details = next(
        (r.display_details for r in records if r.display_details and r.display_details.more_url),
        next((r.display_details for r in records if r.display_details), None),
    )
    if details is None:
        return {"total_found": None, "more_url": None, "more_url_scope": None}
    return {
        "total_found": details.search_total_found,
        "more_url": details.more_url,
        "more_url_scope": details.more_url_scope,
        **(
            {"relaxation": details.search_diagnostics.model_dump(mode="json")}
            if budget is not None
            and details.search_diagnostics
            and details.search_diagnostics.original_upper == nightly_upper(budget)
            else {}
        ),
    }


def offer_from_record(record: EvidenceRecord) -> HotelOffer:
    return HotelOffer.model_validate(record.value).model_copy(
        update={"display_details": record.display_details}
    )


def cards(
    records: tuple[EvidenceRecord, ...],
    request: TravelRequest | None = None,
    *,
    selectable: bool = True,
) -> list[dict[str, object]]:
    output: list[dict[str, object]] = [
        {
            **offer_from_record(record).card(request),
            **(
                {"request_revision": request.revision}
                if selectable
                and request is not None
                and record.applicable(request, datetime.now(UTC))
                else {}
            ),
            **(record.display_details or StoredHotelDetails()).model_dump(
                mode="json", include=HOTEL_CARD_FIELDS
            ),
            **room_assessment(
                HotelOffer.model_validate(record.value).room_type, request
            ).model_dump(mode="json"),
            "evidence_id": str(record.evidence_id),
            "source_ref": record.source_ref,
            "content_version": record.content_version,
            **budget_excess(offer_from_record(record), request),
        }
        for record in (
            records[index]
            for index in room_order(
                [HotelOffer.model_validate(record.value).room_type for record in records], request
            )
        )
    ]
    for card in output:
        if (minutes := station_walk_minutes(card)) is not None:
            card["station_walk_minutes"] = minutes
    return output


def ordered_presentation(
    listed: list[dict[str, object]], request: TravelRequest, priority: tuple[Priority, ...]
) -> list[dict[str, object]]:
    # 每个住宿段独立比较。相同酒店的不同套餐仍可选择。
    groups: dict[tuple[object, ...], list[dict[str, object]]] = {}
    for card in listed:
        stay = card["stay"]
        assert isinstance(stay, dict)
        key = (stay.get("city"), stay.get("start_date"), stay.get("end_date"))
        groups.setdefault(key, []).append(card)
    ranked = []
    for basket in groups.values():
        stay = basket[0]["stay"]
        assert isinstance(stay, dict)
        matching = next(
            (
                seg
                for seg in trip_segments(request)
                if str(seg.arrive) == stay["start_date"]
                and str(seg.depart) == stay["end_date"]
                and same_city(seg.city, stay["city"])
            ),
            None,
        )
        scoped = segment_request(request, matching) if matching else request
        upper = nightly_upper(budget_scope(request, matching) if matching else request)
        segment_priority = priority
        if matching and matching.lodging_preference == "经济型" and "price" not in priority:
            segment_priority = (*priority, "price")
        ordered = display_order(
            basket,
            float(upper) if upper is not None else None,
            segment_priority,
            family=bool(scoped.child_ages),
        )
        if (
            matching
            and matching.lodging_preference
            and wants_upgrade((matching.lodging_preference,))
        ):
            totals = [
                Decimal(str(c["total"]))
                for c in basket
                if c.get("total") is not None and c.get("currency") == scoped.currency
            ]
            for card in ordered:
                if (
                    upgrade_room(str(card["room_type"]))
                    and card.get("total") is not None
                    and card.get("currency") == scoped.currency
                ):
                    features = str(card["room_type"]) + (
                        "，含早餐" if card.get("breakfast") is True else ""
                    )
                    difference = Decimal(str(card["total"])) - min(totals)
                    card["upgrade_note"] = features + (
                        f"；比本段所列最低完整报价贵 {difference:,.0f} {scoped.currency}（整段）"
                        if difference
                        else ""
                    )
            ordered.sort(
                key=lambda c: (
                    upper is not None and c.get("lodging_exceeds_lodging_budget") is not False,
                    not bool(c.get("upgrade_note")),
                )
            )
        ranked.extend(ordered)
    return ranked


def budget_excess(offer: HotelOffer, request: TravelRequest | None) -> dict[str, object]:
    scope = offer.budget_scope(request or offer.request)
    upper, price = nightly_upper(scope), budget_price(offer, scope)
    if upper is None or price is None or price <= upper:
        return {}
    return {
        "budget_excess": str(price - upper),
        "budget_excess_percent": str(((price - upper) / upper * 100).quantize(Decimal("0.1"))),
    }


def segment_presentations(
    records: tuple[EvidenceRecord, ...], request: TravelRequest
) -> list[dict[str, object]]:
    """保留所有住宿段（含无报价的段）；卡片只存一份，比较与乐天入口按段补齐。"""
    groups = []
    for segment in trip_segments(request):
        if segment.depart == segment.arrive:
            continue
        scoped = segment_request(request, segment)
        found = tuple(
            record
            for record in records
            if record.conditions == evidence_conditions(scoped, "hotel_offer")
        )
        groups.append(
            {
                "city": segment.city,
                "check_in": segment.arrive.isoformat(),
                "check_out": segment.depart.isoformat(),
                "evidence_ids": [str(record.evidence_id) for record in found],
                **(
                    {"lodging_preference": segment.lodging_preference}
                    if segment.lodging_preference
                    else {}
                ),
                **({"lodging_budget_unlimited": True} if scoped.lodging_budget_unlimited else {}),
                **(
                    {"lodging_budget": scoped.lodging_budget.model_dump(mode="json")}
                    if scoped.lodging_budget
                    else {}
                ),
                **search_summary(found, budget_scope(request, segment)),
                "comparison": {
                    **(
                        compare(
                            tuple(HotelOffer.model_validate(record.value) for record in found),
                            datetime.now(UTC),
                        )
                        if found
                        else {
                            "comparable": False,
                            "reasons": ["本段尚无酒店候选，请查询后再选择"],
                            "lowest_offer_ids": [],
                            "scope": "本段暂无可比较报价",
                        }
                    ),
                    "budget_relation": lodging_budget_relation(scoped).model_dump(mode="json"),
                    "room_preferences_question": room_preferences_question(scoped),
                },
            }
        )
    return groups


async def validate_hotel_selection(
    db: AsyncSession,
    context: RunContext,
    request: TravelRequest,
    stays: tuple[HotelStay, ...],
    *,
    partial: bool = False,
) -> None:
    """按钮与聊天选酒店共用的唯一服务端校验；不信任客户端的城市/酒店名/价格。

    完整模式要求每个住宿段（单城市就是一段）恰好一条；partial只要求每条都对应一个住宿段。
    """
    segments = list(lodging_segments(request))
    required = {(segment.arrive, segment.depart) for segment in segments}
    given = {(stay.check_in, stay.check_out) for stay in stays}
    if (
        not segments
        or not stays
        or len(given) != len(stays)
        or (not given <= required if partial else given != required)
    ):
        raise ServiceError(422, "validation", "请为每个住宿段选择一家酒店后再规划")
    records = await resolve_records(
        db, context, request, tuple(stay.hotel_evidence_id for stay in stays), datetime.now(UTC)
    )
    for stay, record in zip(stays, records, strict=True):
        segment = next(s for s in segments if s.arrive == stay.check_in)
        if record.kind != "hotel_offer" or record.conditions != evidence_conditions(
            segment_request(request, segment), "hotel_offer"
        ):
            raise ServiceError(422, "validation", "所选酒店报价不属于对应住宿段，请重新选择")
        offer = HotelOffer.model_validate(record.value)
        # 用户决定（2026-10-19）：超预算选择放行，超出额由校验器警告保留。
        if not offer.matches_evidence_conditions(record.conditions) or (
            offer.request.start_date,
            offer.request.end_date,
        ) != (stay.check_in, stay.check_out):
            raise ServiceError(422, "validation", "所选酒店入住日期不匹配，请重新选择")
