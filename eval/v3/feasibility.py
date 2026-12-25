"""v3 硬检查的离线供给检查，只输出题号、检查 ID 和可行性。"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from pydantic import ValidationError

from backend.adapters.evaluation_faults import evaluation_inventory
from backend.adapters.evaluation_places import city_places
from backend.adapters.evaluation_world import EvaluationWorld
from backend.adapters.rakuten import Rakuten
from backend.domain.external_data import GeoPoint
from backend.domain.hotel_recovery import HotelSearchDiagnostics, evaluate, nightly_upper
from backend.domain.hotel_requirements import quote_meets_requirements
from backend.domain.hotels import HotelOffer
from backend.domain.place_names import place_name_key
from backend.domain.room_preferences import room_assessment, room_preferences_question
from backend.domain.schedule_rules import required_places
from backend.domain.travel_request import (
    BudgetRange,
    LodgingBudget,
    RequestLimitError,
    TravelRequest,
    TripSegment,
    check_limits,
    city_key,
    lodging_budget_relation,
    segment_request,
    trip_segments,
)
from backend.services.hotel_shortlist import DISPLAY_LIMIT
from backend.trace_log import FILE_ENV
from eval.core.evaluation_world import phase2_world
from eval.v3.cases import (
    CardCheck,
    HotelCheck,
    HotelWhere,
    RequestFieldCheck,
    StateCheck,
    V3Case,
    ValidatorCheck,
    ValidatorStatusCheck,
    load_cases,
)
from eval.v3.facts import segment_at
from eval.v3.v2_checks import nightly_jpy, number, offer_matches

_STATIC_FIELDS = frozenset({"city", "start_date", "end_date", "adults", "child_ages", "rooms"})


@dataclass(frozen=True)
class Supply:
    cards: tuple[dict[str, object], ...] = ()
    relaxation_tier: Decimal | None = None


@dataclass(frozen=True)
class Finding:
    case_id: str
    check_id: str
    possible: bool


def scopes(case: V3Case) -> tuple[TravelRequest, TravelRequest | None]:
    data = case.setup.request.model_dump() if case.setup is not None else {}
    if case.setup is not None and case.setup.request.segments:
        segments = case.setup.request.segments
        data.update(
            city=segments[0].city, start_date=segments[0].arrive, end_date=segments[-1].depart
        )
    initial = TravelRequest.model_validate(data)
    # 终态只采用明确的结构化断言。未知的自由文本改动仍要用运行时验证。
    final = (
        {} if any(step.new_session or step.switch_user for step in case.user_script) else dict(data)
    )
    upper = None
    price_unit: dict[str, object] = {}
    for check in case.hard_checks:
        if isinstance(check, StateCheck) and isinstance(
            request := check.expect.get("request"), dict
        ):
            if isinstance(budget := request.get("lodging_budget"), dict):
                price_unit = {k: budget[k] for k in ("currency", "basis") if k in budget}
            if isinstance(items := request.get("segments"), list) and items:
                try:
                    stays = tuple(TripSegment.model_validate(item) for item in items)
                except ValidationError:
                    return initial, None
                final.update(
                    segments=stays,
                    city=stays[0].city,
                    start_date=stays[0].arrive,
                    end_date=stays[-1].depart,
                )
        if not isinstance(check, RequestFieldCheck):
            continue
        if check.field in _STATIC_FIELDS and check.op in {"equals", "unset"}:
            final[check.field] = check.value if check.op == "equals" else None
        elif check.field == "lodging_budget_upper" and check.op == "equals":
            upper = number(check.value)
    if (
        isinstance(city := final.get("city"), str)
        and initial.city is not None
        and city_key(city) == city_key(initial.city)
    ):
        final["city"] = initial.city
    elif city != initial.city:
        final["hotel_search_location"] = None
    try:
        if upper is not None:
            lodging = initial.lodging_budget or LodgingBudget(
                amount=BudgetRange(upper=upper), basis="per_room_night", currency=initial.currency
            )
            final["lodging_budget"] = LodgingBudget.model_validate(
                {
                    "amount": BudgetRange(lower=lodging.amount.lower, upper=upper),
                    "basis": lodging.basis,
                    "currency": lodging.currency,
                    **price_unit,
                }
            )
            final["lodging_budget_unlimited"] = False
        return initial, TravelRequest.model_validate(final)
    except ValidationError:
        return initial, None


def cards(offers: Sequence[HotelOffer], request: TravelRequest) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            **offer.card(request),
            **(
                offer.display_details.model_dump(mode="json", include={"latitude", "longitude"})
                if offer.display_details
                else {}
            ),
            **room_assessment(offer.room_type, request).model_dump(mode="json"),
        }
        for offer in offers
    )


async def quote(
    provider: Rakuten,
    world: EvaluationWorld,
    request: TravelRequest | None,
    segment: int,
    *,
    empty: bool,
) -> Supply | None:
    if empty:
        return Supply()
    if request is None:
        return None
    missing = request.hotel_requirements()
    if missing:
        return Supply() if missing == ("overnight_stay",) else None
    try:
        check_limits(request, _STATIC_FIELDS, world.today)
    except RequestLimitError:
        return Supply()
    scope = segment_at(request, segment)
    if scope is None or lodging_budget_relation(request).status == "conflict":
        return Supply()
    scoped = segment_request(request, scope)
    key = city_key(scoped.hotel_search_location or scope.city)
    city = next((item for item in world.cities if city_key(item.city) == key), None)
    if city is None or room_preferences_question(scoped):
        return Supply()
    point = GeoPoint(name=city.city, latitude=city.latitude, longitude=city.longitude)
    # 这是题库的供给普查。事先知道合成世界的所有酒店 ID，逐店核价，不受推荐取样窗口限制。
    inventory: list[HotelOffer] = []
    for hotel in city.hotels:
        quotes = await provider.search(scoped, point, hotel_id=str(hotel.number), limit=1)
        inventory.extend(
            offer
            for offer in quotes
            if quote_meets_requirements(scoped, offer.room_type, offer.breakfast, offer.refundable)
            is not False
        )
    diagnosis = HotelSearchDiagnostics(steps=["price_sorted_fixture"])
    offers = evaluate(tuple(inventory), request, diagnosis, limit=len(inventory))
    return Supply(cards(offers, scoped), diagnosis.tier)


def relaxed_scope(request: TravelRequest, tier: Decimal) -> TravelRequest:
    lodging = request.lodging_budget
    assert lodging is not None and lodging.amount.upper is not None
    # 同预算卡服务：档位作用于原来记录的金额，再按原单位向上取分。
    upper = (lodging.amount.upper * tier).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    amount = BudgetRange(lower=lodging.amount.lower, upper=upper)
    return request.model_copy(
        update={"lodging_budget": lodging.model_copy(update={"amount": amount})}
    )


def hotel_possible(
    check: HotelCheck,
    pool: Sequence[Mapping[str, object]],
    segment: TripSegment | None,
) -> bool:
    where = check.where or HotelWhere()
    candidates = {str(card.get("hotel_id")) for card in pool}
    matching = {str(card.get("hotel_id")) for card in pool if offer_matches(card, where, segment)}
    if check.scope == "selected":
        return bool(matching)
    minimum_matching = max(check.first_n_match or 0, check.min_matching or 0)
    if check.where is not None and check.first_n_match is None and check.min_matching is None:
        minimum_matching = 1
    minimum_shown = max(minimum_matching, check.min_offers or 0)
    ceiling = len(candidates)
    if check.turn == "latest":
        ceiling = min(ceiling, DISPLAY_LIMIT)
    if check.max_offers is not None:
        ceiling = min(ceiling, check.max_offers)
    return minimum_shown <= ceiling and minimum_matching <= len(matching)


def must_visit_possible(request: TravelRequest | None, world: EvaluationWorld) -> bool | None:
    if request is None:
        return None
    requested = {
        place_name_key(name) for text in request.hard_constraints for name in required_places(text)
    }
    cities = {city_key(segment.city) for segment in trip_segments(request)}
    if not cities and request.city:
        cities = {city_key(request.city)}
    if not requested or not cities:
        return None
    known = {
        place_name_key(name)
        for city in world.cities
        if city_key(city.city) in cities
        for place in city_places(city.city, city.latitude, city.longitude)
        for name in (place.name, *place.aliases)
    }
    return requested <= known


def rain_possible(
    case: V3Case,
    check: ValidatorCheck | ValidatorStatusCheck,
    request: TravelRequest | None,
    world: EvaluationWorld,
) -> bool | None:
    if request is None or not request.start_date or not request.end_date:
        return None
    try:
        check_limits(request, _STATIC_FIELDS, world.today)
    except RequestLimitError:
        return False
    mode = case.world_needs.get("weather") if isinstance(case.world_needs, dict) else None
    if mode not in ("rain", "sunny", "mixed"):
        if isinstance(check, ValidatorCheck) or check.expect == "present":
            mode = "rain"
        elif case.category == "rain_day":
            mode = {
                "no-forced-backup-needed": "sunny",
                "no-unresolved-rain-items": "mixed",
            }.get(check.id)
    days = [
        world.weather_by_date.get(request.start_date + timedelta(days=offset), "sunny")
        for offset in range((request.end_date - request.start_date).days + 1)
    ]
    if mode == "rain":
        return all(day == "rain" for day in days)
    if mode == "sunny":
        return all(day == "sunny" for day in days)
    if mode == "mixed":
        # v2 混合对照是雨窗后转晴；每个日历日使用同一个六城合成定义。
        return "rain" in days and "sunny" in days and days == sorted(days)
    return None


async def check_case(provider: Rakuten, world: EvaluationWorld, case: V3Case) -> list[Finding]:
    initial, final = scopes(case)
    surveys: dict[tuple[bool, int], Supply | None] = {}

    async def survey(before: bool, segment: int) -> Supply | None:
        key = (before, segment)
        if key not in surveys:
            surveys[key] = await quote(
                provider, world, initial if before else final, segment, empty=case.fault == "empty"
            )
        return surveys[key]

    budget_step = any(
        step.card and step.card.kind == "budget_relaxation" and step.card.option == "accept"
        for step in case.user_script
    )
    budget_hard_check = any(
        isinstance(check, CardCheck) and check.kind == "budget_relaxation"
        for check in case.hard_checks
    )
    requires_acceptance = budget_step and budget_hard_check
    first_tiers: set[Decimal] = set()
    source_surveys = []
    if budget_hard_check:
        source_surveys = [
            await survey(True, index)
            for index, segment in enumerate(trip_segments(initial))
            if segment.depart > segment.arrive
        ]
        first_tiers = {
            supply.relaxation_tier
            for supply in source_surveys
            if supply is not None and supply.relaxation_tier is not None
        }
    known_budget = bool(source_surveys) and all(result is not None for result in source_surveys)
    findings = []
    for check in case.hard_checks:
        possible: bool | None = None
        if isinstance(check, HotelCheck):
            final_segment = segment_at(final, check.segment) if final is not None else None
            if requires_acceptance and (known_budget or first_tiers):
                # 首次能出卡的住宿段由运行时选择。任一可达首档能供应就视为可行。
                possible = False
                for tier in sorted(first_tiers):
                    request = relaxed_scope(initial, tier)
                    supply = await quote(
                        provider, world, request, check.segment, empty=case.fault == "empty"
                    )
                    upper = nightly_upper(request)
                    if supply is None or upper is None:
                        continue
                    pool = tuple(
                        card
                        for card in supply.cards
                        if (price := nightly_jpy(card)) is not None and price <= upper
                    )
                    if hotel_possible(check, pool, final_segment):
                        possible = True
                        break
            else:
                terminal = await survey(False, check.segment)
                earlier = (
                    await survey(True, check.segment)
                    if check.scope == "shown" and check.turn == "any" and initial != final
                    else None
                )
                if terminal is not None or earlier is not None:
                    pool = (
                        *(terminal.cards if terminal else ()),
                        *(earlier.cards if earlier else ()),
                    )
                    # 有一个已知候选足以证实可行。若终态仍缺信息，不能用较早缺口断言不可行。
                    feasible = hotel_possible(check, pool, final_segment)
                    possible = feasible if terminal is not None or feasible else None
        elif isinstance(check, CardCheck) and check.kind == "budget_relaxation":
            if case.fault == "empty" or known_budget or first_tiers:
                possible = bool(first_tiers)
        elif isinstance(check, (ValidatorCheck, ValidatorStatusCheck)):
            if check.code == "must_visit":
                possible = must_visit_possible(final, world)
            elif check.code in {"rain_plan", "rain_plan_required"}:
                possible = rain_possible(case, check, final, world)
        if possible is not None:
            findings.append(Finding(case.case_id, check.id, possible))
    return findings


async def check_cases(cases: Sequence[V3Case]) -> list[Finding]:
    world = phase2_world()
    results = []
    async with evaluation_inventory(world) as provider:
        for case in cases:
            results.extend(await check_case(provider, world, case))
    return results


def main(argv: Sequence[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    os.environ.pop(FILE_ENV, None)
    try:
        if len(args) != 1:
            raise ValueError
        cases = load_cases(Path(args[0]))
        if not cases:
            raise ValueError
        findings = asyncio.run(check_cases(cases))
    except Exception:
        # 异常可能包含题文、输入值或文件路径。错误正文固定，不输出底层异常。
        print("静态可行性检查输入无效或未能完成。", file=sys.stderr)
        return 2
    for item in findings:
        print(f"{item.case_id}\t{item.check_id}\t{'可行' if item.possible else '不可行'}")
    return int(any(not item.possible for item in findings))


if __name__ == "__main__":
    raise SystemExit(main())
