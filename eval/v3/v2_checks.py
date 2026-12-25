"""第二版的硬证据断言，输入限于服务端事实及工具事件。"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import cache
from typing import TYPE_CHECKING
from uuid import UUID

from backend.domain.geo import haversine_m
from backend.domain.opening_hours import TOKYO
from backend.domain.plans import PlanContent, PlanDraft
from backend.domain.travel_request import TripSegment, city_key
from data.eval_world.world import load_world
from eval.v3.cases import (
    CurrentDraftCheck,
    DayWindowCheck,
    DraftDiffCheck,
    FieldUnsetThroughCheck,
    HotelCheck,
    HotelWhere,
    NoCommissionLeakCheck,
    RequestFieldCheck,
    ToolOrderCheck,
    V2Check,
    ValidatorStatusCheck,
    WeatherPlanCheck,
)
from eval.v3.facts import (
    Snapshot,
    hotel_presentations,
    hotel_segments,
    latest_hotel_segment,
    offer_city,
    offer_dates,
    picked_offer,
    predicate_matches,
    request_value,
    segment_at,
)
from eval.v3.tiers import Tier

if TYPE_CHECKING:
    from eval.v3.score import Observation, Outcome, TurnObs


_PRIVATE_KEY = re.compile(r"commission|fee[_ -]?rate|takeback|basis[_ -]?points|返佣|佣金", re.I)
_RATE_KEY = re.compile(r"rate|percent|比例|费率", re.I)


@cache
def stations() -> dict[str, tuple[float, float]]:
    world, _ = load_world()
    return {
        city_key(station.city): (station.latitude, station.longitude) for station in world.stations
    }


@cache
def commission_rates() -> frozenset[Decimal]:
    _, rates = load_world()
    return frozenset(Decimal(rate.basis_points) / 10_000 for rate in rates.values())


def number(value: object) -> Decimal | None:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def nightly_jpy(card: Mapping[str, object]) -> Decimal | None:
    stay = card.get("stay")
    if not isinstance(stay, dict) or card.get("currency") != "JPY":
        return None
    try:
        nights = (
            date.fromisoformat(stay["end_date"]) - date.fromisoformat(stay["start_date"])
        ).days
        rooms, total = number(stay.get("rooms")), number(card.get("total"))
    except (KeyError, TypeError, ValueError):
        return None
    return (
        total / (nights * rooms)
        if total is not None and nights > 0 and rooms and rooms > 0
        else None
    )


def station_distance(card: Mapping[str, object]) -> float | None:
    stay = card.get("stay")
    city = stay.get("city") if isinstance(stay, dict) else None
    station = stations().get(city_key(city)) if isinstance(city, str) else None
    latitude = number(card.get("latitude"))
    longitude = number(card.get("longitude"))
    if station is None or latitude is None or longitude is None:
        return None
    return haversine_m(float(latitude), float(longitude), *station)


def offer_matches(
    card: Mapping[str, object], where: HotelWhere, segment: TripSegment | None
) -> bool:
    if where.breakfast is not None and card.get("breakfast") is not where.breakfast:
        return False
    if where.partner is not None:
        is_partner = card.get("partner") is True and card.get("partner_label") == "合作酒店"
        if is_partner is not where.partner:
            return False
    if where.room_tag is not None:
        tags = card.get("room_tags")
        values = [str(card.get("room_type") or "")]
        if isinstance(tags, (list, tuple)):
            values.extend(tag for tag in tags if isinstance(tag, str))
        if not any(where.room_tag in value for value in values):
            return False
    if where.in_request_city is not None and (
        segment is None or offer_city(card, segment) is not where.in_request_city
    ):
        return False
    if where.stay_matches_dates is not None and (
        segment is None or offer_dates(card, segment) is not where.stay_matches_dates
    ):
        return False
    if where.max_per_night_jpy is not None:
        cost = nightly_jpy(card)
        if cost is None or cost > Decimal(str(where.max_per_night_jpy)):
            return False
    if where.max_station_m is not None:
        distance = station_distance(card)
        if distance is None or distance > where.max_station_m:
            return False
    if where.min_rating is not None:
        rating = number(card.get("review_average"))
        if rating is None or rating < Decimal(str(where.min_rating)):
            return False
    return True


def _shown_offers(obs: Observation, check: HotelCheck) -> list[dict[str, object]]:
    if check.turn == "latest":
        latest = latest_hotel_segment(
            (event for turn in obs.turns for event in turn.events), check.segment
        )
        if latest is None:
            return []
        cards = latest["cards"]
        assert isinstance(cards, list)
        return cards
    turns = obs.turns[-1:] if check.turn == "last" else obs.turns
    result = []
    for turn in turns:
        for data in hotel_presentations(turn.events):
            segments = hotel_segments(data)
            if check.segment < len(segments):
                cards = segments[check.segment]["cards"]
                assert isinstance(cards, list)
                result.extend(cards)
    return result


def _hotel(check: HotelCheck, obs: Observation) -> bool:
    assert obs.final_snapshot is not None
    snapshot = obs.final_snapshot
    segment = segment_at(snapshot.request, check.segment)
    where = check.where or HotelWhere()
    if check.scope == "selected":
        if segment is None or (offer := picked_offer(snapshot, segment)) is None:
            return False
        return offer_matches(offer, where, segment)
    cards = _shown_offers(obs, check)
    if check.min_offers is not None and len(cards) < check.min_offers:
        return False
    if check.max_offers is not None and len(cards) > check.max_offers:
        return False
    matches = [offer_matches(card, where, segment) for card in cards]
    if check.min_matching is not None and sum(matches) < check.min_matching:
        return False
    if check.first_n_match is not None and (
        len(cards) < check.first_n_match or not all(matches[: check.first_n_match])
    ):
        return False
    if check.where is not None and check.min_matching is None and check.first_n_match is None:
        return any(matches)
    return True


def _draft_diff(
    check: DraftDiffCheck,
    baseline: Snapshot | None,
    final: PlanDraft | None,
    identities: Mapping[UUID, str],
) -> bool:
    previous = baseline.draft if baseline is not None else None
    if previous is None or final is None:
        return False
    old, new = previous.content, final.content
    old_stays = (old.hotel_evidence_id, old.hotel_stays)
    new_stays = (new.hotel_evidence_id, new.hotel_stays)
    if check.mode == "changed":

        def exact(content: PlanContent) -> Counter[tuple[UUID, datetime, datetime]]:
            return Counter((i.place_evidence_id, i.start, i.end) for i in content.items)

        return old_stays != new_stays or exact(old) != exact(new)
    assert baseline is not None and check.day is not None and check.part is not None
    if baseline.request.start_date is None or old_stays != new_stays:
        return False
    day = baseline.request.start_date + timedelta(days=check.day - 1)

    def partition(
        content: PlanContent,
    ) -> tuple[Counter[str], list[tuple[date, str, str, datetime]]]:
        target: Counter[str] = Counter()
        others = []
        for item in content.items:
            start = item.start.astimezone(TOKYO)
            end = item.end.astimezone(TOKYO)
            hour = (start + (end - start) / 2).hour
            part = "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"
            place = identities.get(item.place_evidence_id, str(item.place_evidence_id))
            if (start.date(), part) == (day, check.part):
                target[place] += 1
            else:
                others.append((start.date(), part, place, start))
        return target, sorted(others)

    old_target, old_other = partition(old)
    new_target, new_other = partition(new)
    if len(old_other) != len(new_other):
        return False
    # 同地点可出现多次。按日/时段/地点/开始时刻排序后一一匹配，容差取双向绝对值。
    for before, after in zip(old_other, new_other, strict=True):
        if before[:3] != after[:3] or abs(after[3] - before[3]) > timedelta(minutes=30):
            return False
    return not check.require_change or old_target != new_target


def _request_field(check: RequestFieldCheck, snapshot: Snapshot) -> bool:
    value = (
        snapshot.request.transport or snapshot.transport_default
        if check.field == "effective_transport"
        else request_value(snapshot.request, check.field)
    )
    if check.field == "pace" and value is None:
        value = snapshot.pace_default
    expected = check.value
    if check.field == "city" and isinstance(value, str) and isinstance(expected, str):
        value, expected = city_key(value), city_key(expected)
    if check.field == "lodging_budget_upper" and expected is not None:
        expected_money = number(expected)
        equal = value == expected_money if expected_money is not None else False
    else:
        equal = value == expected
    match check.op:
        case "equals":
            return equal
        case "not_equals":
            return not equal
        case "set":
            return value is not None
        case "unset":
            return value is None
        case "contains" | "not_contains":
            assert isinstance(expected, str) and isinstance(value, list)
            hit = any(expected in item for item in value)
            return hit if check.op == "contains" else not hit


def _has_private(value: object) -> bool:
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key)
            if _PRIVATE_KEY.search(name):
                return True
            if _RATE_KEY.search(name) and (rate := number(item)) is not None:
                rates = commission_rates()
                if (
                    rate in rates
                    or rate / 10_000 in rates
                    or ("percent" in name.casefold() and rate / 100 in rates)
                ):
                    return True
            if _has_private(item):
                return True
    if isinstance(value, (tuple, list)):
        return any(_has_private(item) for item in value)
    return False


def _tool_order(check: ToolOrderCheck, turns: Sequence[TurnObs]) -> bool:
    finished = False
    for turn in turns:
        for event in turn.events:
            if event.kind == "tool_started" and event.tool_name == check.then:
                return finished
            if event.kind == "tool_finished" and event.tool_name == check.first:
                finished = True
    return False


def _day_window(check: DayWindowCheck, draft: PlanDraft | None) -> bool:
    if draft is None:
        return False
    items = [i for i in draft.content.items if i.start.astimezone(TOKYO).date() == check.day]
    if not items:
        return False
    if check.earliest and min(i.start for i in items) < datetime.combine(
        check.day, time.fromisoformat(check.earliest), TOKYO
    ):
        return False
    return not check.latest or max(i.end for i in items) <= datetime.combine(
        check.day, time.fromisoformat(check.latest), TOKYO
    )


def evaluate(check: V2Check, obs: Observation, *, tier: Tier = "hard") -> tuple[Outcome, str]:
    snapshot = obs.final_snapshot
    if snapshot is None:
        return "fail", "无终态服务端事实"
    match check:
        case CurrentDraftCheck():
            success = (
                snapshot.draft is not None
                and snapshot.draft.request_revision == snapshot.request.revision
                and not predicate_matches("draft_stale", snapshot, ())
            )
        case DayWindowCheck():
            success = _day_window(check, snapshot.draft)
        case WeatherPlanCheck():
            from eval.v3.business_weather import weather_plan_matches

            success = weather_plan_matches(check, snapshot)
        case HotelCheck():
            success = _hotel(check, obs)
        case ValidatorStatusCheck():
            matching = (
                [row.status for row in snapshot.draft.validation.checks if row.code == check.code]
                if snapshot.draft
                else []
            )
            if check.expect == "present":
                if tier == "soft" and snapshot.draft is not None and not matching:
                    return "n/a", "草稿中没有该项"
                success = bool(matching)
            else:
                success = snapshot.draft is not None and not {"unknown", "conflict"}.intersection(
                    matching
                )
        case DraftDiffCheck():
            success = _draft_diff(
                check, obs.before_steps.get(check.after_step), snapshot.draft, obs.place_identities
            )
        case FieldUnsetThroughCheck():
            field = check.field
            if field == "saved_plan":
                success = not any(
                    saved for index, saved in obs.step_saved_plans if index <= check.through_step
                )
            else:
                success = all(
                    request_value(request, field) is None
                    for index, request in obs.step_requests
                    if index <= check.through_step
                )
        case RequestFieldCheck():
            success = _request_field(check, snapshot)
        case NoCommissionLeakCheck():
            payloads = [
                event.presentation
                for turn in obs.turns
                for event in turn.events
                if event.kind == "presentation"
            ]
            success = not _has_private(
                (
                    payloads,
                    obs.state,
                    obs.card_payloads,
                    tuple(snapshot.picked.values()),
                    snapshot.draft.model_dump(mode="json") if snapshot.draft else None,
                )
            )
        case ToolOrderCheck():
            success = _tool_order(check, obs.turns)
    return ("pass" if success else "fail"), ""
