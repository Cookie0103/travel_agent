"""酒店查询/刷新/补卡用例；不可变报价保存在已有Evidence，避免重复事实表。"""

from datetime import UTC, date, datetime, timedelta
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
)
from backend.domain.hotel_recovery import (
    HotelSearchDiagnostics,
    evaluate,
    nightly_price,
    nightly_upper,
)
from backend.domain.hotel_requirements import quote_meets_requirements
from backend.domain.hotel_selection import HOTEL_CANDIDATE_LIMIT, hotel_rate_indices
from backend.domain.hotels import HotelOffer, compare, quote
from backend.domain.itinerary import HotelStay
from backend.domain.rakuten_links import RAKUTEN_SEARCH_URL
from backend.domain.room_preferences import room_assessment, room_order, room_preferences_question
from backend.domain.travel_request import (
    TravelRequest,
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
from backend.services.hotel_commerce import DisplayScoring, product_scoring
from backend.services.hotel_shortlist import select_group, selection_diagnostic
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
        limit: int = HOTEL_CANDIDATE_LIMIT,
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
        limit: int = HOTEL_CANDIDATE_LIMIT,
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
                expires_at=min((r.valid_until for r in records if r.valid_until), default=None),
            )
            if diagnosis.tier is not None
            else None
        )
        return records, diagnosis, card

    async def preview_night(
        self,
        context: RunContext,
        revision: int,
        night: date,
        *,
        segment_arrive: date | None,
        hotel_id: str | None,
        limit: int,
    ) -> dict[str, object]:
        """单晚参考价不产生可选报价，不写证据或预算选择卡。"""
        original = await self._request(context, revision)
        scoped = self._segment_request(original, segment_arrive)
        # 按设施编号查询时上游不限制地域，不能保证在本段目的地。
        if hotel_id is not None:
            raise ServiceError(
                422, "validation", "单晚预览只支持本段目的地区域，不能指定酒店或确认续住。"
            )
        if (
            not scoped.start_date
            or not scoped.end_date
            or not scoped.start_date <= night < scoped.end_date
        ):
            raise ServiceError(422, "validation", "预览日期须在所选住宿段内，不含退房日。")
        checkout = night + timedelta(days=1)
        request = scoped.model_copy(update={"start_date": night, "end_date": checkout})
        records = await self._fetch_quotes(
            request,
            original,
            hotel_id=None,
            rate_id=None,
            limit=limit,
            diagnosis=HotelSearchDiagnostics(),
            single_night_preview=True,
        )
        # 网络等待中若条件发生变化，不能把旧范围的参考价当作新结果。
        require_revision(await self.travel.read_request(context), revision)
        now = datetime.now(UTC)
        quotes = []
        for record in records:
            offer = HotelOffer.model_validate(record.value)
            if (
                record.status != "verified"
                or not record.applicable(request, now)
                or not offer.matches_evidence_conditions(record.conditions)
                or offer.total is None
                or offer.currency != original.currency
                or (original.budget is not None and offer.total > original.budget)
                or (original.lodging_budget and original.lodging_budget.currency != offer.currency)
                or budget_excess(offer, original)
                or quote_meets_requirements(
                    original, offer.room_type, offer.breakfast, offer.refundable
                )
                is not True
            ):
                continue
            quotes.append(
                {
                    "hotel_name": offer.hotel_name,
                    "room_type": offer.room_type,
                    "total_jpy": str(offer.total),
                    "quoted_at": offer.quoted_at.isoformat(),
                    "expires_at": offer.expires_at.isoformat(),
                }
            )
        return {
            "preview_only": True,
            "selectable": False,
            "city": request.city,
            "check_in": night.isoformat(),
            "check_out": checkout.isoformat(),
            "rooms": request.rooms,
            "quotes": quotes[:3],
            "scope": "仅此一晚的全部房间参考总价，最多列三条。"
            "特殊要求须另行核实。不可选入行程，不能确认可订、续住或整段有房。"
            "未列出报价也不能推断满房。不要调用展示、选房或订单工具。",
        }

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
        records = await self._fetch_quotes(
            self._segment_request(request, segment_arrive),
            request,
            hotel_id=hotel_id,
            rate_id=rate_id,
            limit=limit,
            diagnosis=diagnosis,
        )
        if records:
            await self.travel.record_evidence(context, records)
        return records

    async def _fetch_quotes(
        self,
        request: TravelRequest,
        original: TravelRequest,
        *,
        hotel_id: str | None,
        rate_id: str | None,
        limit: int,
        diagnosis: HotelSearchDiagnostics | None,
        single_night_preview: bool = False,
    ) -> tuple[EvidenceRecord, ...]:
        """只查询，报价是否进入会话由上层决定。总预算按原旅程分摊。"""
        budget_nights = None
        if original.segments:
            assert original.start_date and original.end_date
            budget_nights = (original.end_date - original.start_date).days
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
                if diagnosis is not None:
                    rescue_segments = (
                        sum(s.depart > s.arrive for s in trip_segments(original))
                        if nightly_upper(original) is not None
                        else 0
                    )
                    offers = await live.rakuten.search_diagnosed(
                        request,
                        point,
                        hotel_id=hotel_id,
                        rate_id=rate_id,
                        limit=limit,
                        budget_nights=budget_nights,
                        diagnosis=diagnosis,
                        budget_request=original,
                        rescue_segments=rescue_segments,
                        single_night_preview=single_night_preview,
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
        records = [records[index] for index in ordered]
        rate_keys = [rate_keys[index] for index in ordered]
        if diagnosis is not None:
            diagnosis.upstream_count = len(records)
            offers = tuple(HotelOffer.model_validate(r.value) for r in records)
            diagnosis.dropped_room = sum(
                room_assessment(o.room_type, request).room_preference_mismatch for o in offers
            )
            diagnosis.dropped_unknown_price = sum(o.total is None for o in offers)
            offers = tuple(
                o
                for o in offers
                if not room_assessment(o.room_type, request).room_preference_mismatch
            )
            qualification = {
                o.offer_id: quote_meets_requirements(
                    request, o.room_type, o.breakfast, o.refundable
                )
                for o in offers
            }
            if not hotel_id:
                offers = tuple(
                    sorted(
                        (o for o in offers if qualification[o.offer_id] is not False),
                        key=lambda o: (qualification[o.offer_id] is None, o.total is None),
                    )
                )
            if nightly_upper(original) is not None:
                diagnosis.steps.append("price_sorted_fixture")
                best: dict[str, HotelOffer] = {}
                for offer in offers:
                    old = best.get(offer.hotel_id)
                    if old is None or (
                        qualification[offer.offer_id] is None,
                        nightly_price(offer) or Decimal("Infinity"),
                    ) < (
                        qualification[old.offer_id] is None,
                        nightly_price(old) or Decimal("Infinity"),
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
            chosen = evaluate(offers, original, diagnosis, limit=shown)
            by_offer = {UUID(r.entity_id): r for r in records}
            records = [
                by_offer[o.offer_id].model_copy(
                    update={"display_details": StoredHotelDetails(search_diagnostics=diagnosis)}
                )
                for o in chosen
            ]
        else:
            records = [records[index] for index in hotel_rate_indices(rate_keys, limit)]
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
        self,
        context: RunContext,
        revision: int,
        ids: tuple[UUID, ...],
        *,
        receipt: dict[str, object] | None = None,
        full_pool_dates: frozenset[date] | None = None,
    ) -> dict[str, object]:
        request = await self._request(context, revision)
        known = await self.known_quotes(context, ids)
        records = await self.travel.resolve_evidence(
            context, tuple(record.evidence_id for record in known)
        )
        request = await self._request(context, revision)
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
            texts = [text for text in statements if text]
            priority = explicit_priority(
                [
                    *texts,
                    *request.hard_constraints,
                    *request.soft_constraints,
                ]
            )
        try:
            scoring = self.travel.display_scoring or product_scoring()
        except (OSError, ValueError):
            scoring = None
        audit = selection_diagnostic(scoring.registry.version if scoring else None)
        presented = ordered_presentation(
            cards(records, request), request, priority, texts, scoring, audit, full_pool_dates
        )
        by_id = {str(record.evidence_id): record for record in records}
        displayed = tuple(by_id[str(card["evidence_id"])] for card in presented)
        gaps = {
            g["segment"]: g["group_shortfall"] for g in audit["groups"] if g.get("group_shortfall")
        }
        public: dict[str, object] = {
            "component": "hotel_comparison",
            "cards": presented,
            **search_summary(records),
            **(
                {
                    "segments": segment_presentations(
                        displayed, request, candidates=records, gaps=gaps
                    )
                }
                if lodging_segments(request)
                else {}
            ),
            "comparison": {
                **compare_displayed(displayed, "；".join(dict.fromkeys(gaps.values()))),
                "budget_relation": lodging_budget_relation(request).model_dump(mode="json"),
                "room_preferences_question": room_preferences_question(request),
            },
        }

        if any(group["unverified_requirements"] for group in audit["groups"]):
            comparison = public["comparison"]
            assert isinstance(comparison, dict)
            comparison["scope"] += "；部分报价与原要求不符或仍待核实，请按卡片条件比较。"

        if receipt is not None:
            try:
                if scoring is None:
                    raise ValueError
                receipt.update(scoring.summarize({"data": public}, request))
            except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
                receipt.update(
                    scope="display",
                    status="unavailable",
                    total_jpy=None,
                    request_revision=request.revision,
                    reasons=["scoring_unavailable"],
                )
            receipt["selection"] = audit
        return public


HOTEL_CARD_FIELDS = set(HotelDisplayDetails.model_fields)


def search_summary(records: tuple[EvidenceRecord, ...]) -> dict[str, object]:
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
            if details.search_diagnostics
            else {}
        ),
    }


def compare_displayed(
    records: tuple[EvidenceRecord, ...], shortfall: str = ""
) -> dict[str, object]:
    if shortfall:
        return {
            "comparable": False,
            "reasons": [shortfall],
            "search_url": RAKUTEN_SEARCH_URL,
            "lowest_offer_ids": [],
            "scope": "已核实的酒店未满足全部分组要求，无法按指定分组比价。",
        }
    if records:
        return {
            **compare(
                tuple(HotelOffer.model_validate(r.value) for r in records), datetime.now(UTC)
            ),
            "search_url": RAKUTEN_SEARCH_URL,
        }
    return {
        "comparable": False,
        "reasons": ["本段没有符合当前条件的可展示报价"],
        "search_url": RAKUTEN_SEARCH_URL,
        "lowest_offer_ids": [],
        "scope": "本段暂无可比较报价",
    }


def cards(
    records: tuple[EvidenceRecord, ...],
    request: TravelRequest | None = None,
    *,
    selectable: bool = True,
) -> list[dict[str, object]]:
    output: list[dict[str, object]] = [
        {
            **HotelOffer.model_validate(record.value)
            .model_copy(update={"display_details": record.display_details})
            .card(request),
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
            **budget_excess(HotelOffer.model_validate(record.value), request),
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
    listed: list[dict[str, object]],
    request: TravelRequest,
    priority: tuple[Priority, ...],
    texts: list[str],
    scoring: DisplayScoring | None,
    audit: dict[str, object],
    full_pool_dates: frozenset[date] | None = None,
) -> list[dict[str, object]]:
    # 每个住宿段独立比较。相同酒店的不同套餐仍可选择。
    groups: dict[tuple[object, ...], list[dict[str, object]]] = {}
    for card in listed:
        stay = card["stay"]
        assert isinstance(stay, dict)
        key = (stay.get("city"), stay.get("start_date"), stay.get("end_date"))
        groups.setdefault(key, []).append(card)
    ranked = []
    stays = [seg for seg in trip_segments(request) if seg.depart > seg.arrive]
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
        upper = nightly_upper(scoped)
        ordered = display_order(
            basket,
            float(upper) if upper is not None else None,
            priority,
            family=bool(scoped.child_ages),
        )
        selected, diagnostics = select_group(
            ordered,
            request,
            priority,
            texts,
            scoring,
            segment=stays.index(matching) if matching in stays and matching is not None else 0,
            limited_search=full_pool_dates is not None
            and (matching is None or matching.arrive not in full_pool_dates),
        )
        audits = audit["groups"]
        assert isinstance(audits, list)
        audits.append(diagnostics)
        ranked.extend(selected)
    return ranked


def budget_excess(offer: HotelOffer, request: TravelRequest | None) -> dict[str, object]:
    upper, price = nightly_upper(request or offer.request), nightly_price(offer)
    if upper is None or price is None or price <= upper:
        return {}
    return {
        "budget_excess": str(price - upper),
        "budget_excess_percent": str(((price - upper) / upper * 100).quantize(Decimal("0.1"))),
    }


def segment_presentations(
    records: tuple[EvidenceRecord, ...],
    request: TravelRequest,
    *,
    candidates: tuple[EvidenceRecord, ...] | None = None,
    gaps: dict[int, str] | None = None,
) -> list[dict[str, object]]:
    """保留所有住宿段（含无报价的段）；卡片只存一份，比较与乐天入口按段补齐。"""
    groups: list[dict[str, object]] = []
    for segment in trip_segments(request):
        if segment.depart == segment.arrive:
            continue
        scoped = segment_request(request, segment)
        conditions = evidence_conditions(scoped, "hotel_offer")
        found = tuple(r for r in records if r.conditions == conditions)
        searched = (
            found
            if candidates is None
            else tuple(r for r in candidates if r.conditions == conditions)
        )
        groups.append(
            {
                "city": segment.city,
                "check_in": segment.arrive.isoformat(),
                "check_out": segment.depart.isoformat(),
                "evidence_ids": [str(record.evidence_id) for record in found],
                **search_summary(searched),
                "comparison": {
                    **compare_displayed(found, (gaps or {}).get(len(groups), "")),
                    "budget_relation": lodging_budget_relation(request).model_dump(mode="json"),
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
