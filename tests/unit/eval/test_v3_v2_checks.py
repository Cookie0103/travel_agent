"""v2 的每个谓词与每类检查都有独立的通过和失败证据。"""

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.execution import EventKind, RunContext, RuntimeEvent
from backend.domain.hotel_flow import HotelPick
from backend.domain.itinerary import ValidationCheck, ValidationReport
from backend.domain.plans import PlanContent, PlanDraft, PlanItem, draft_request_scope
from backend.domain.travel_request import TravelRequest
from backend.tools.contracts import ToolResult
from backend.tools.execution import empty_hotel_payload
from eval.v3.cases import Check, V3Case
from eval.v3.facts import Snapshot, predicate_matches, selected_cards
from eval.v3.score import Observation, TurnObs, run_check, score_trial
from eval.v3.v2_checks import commission_rates

DAY = date(2026, 11, 10)
END = date(2026, 11, 13)
NOW = datetime(2026, 11, 10, 12, tzinfo=UTC)
CONTEXT = RunContext(uuid4())
REQUEST = TravelRequest(
    city="東京",
    start_date=DAY,
    end_date=END,
    adults=2,
    child_ages=(),
    rooms=1,
    transport="walk",
    hard_constraints=("节奏：标准",),
)
OFFER = {
    "evidence_id": str(uuid4()),
    "breakfast": True,
    "latitude": 35.681236,
    "longitude": 139.767125,
    "partner": True,
    "partner_label": "合作酒店",
    "total": "27000",
    "currency": "JPY",
    "room_type": "家庭房",
    "review_average": 4.5,
    "stay": REQUEST.model_dump(
        mode="json", include={"city", "start_date", "end_date", "adults", "child_ages", "rooms"}
    ),
}
EVIDENCE: TypeAdapter[Check] = TypeAdapter(Check)


def draft(*hours: int, check: ValidationCheck | None = None) -> PlanDraft:
    items = tuple(
        PlanItem(
            place_evidence_id=CONTEXT.session_id,
            start=NOW.replace(hour=hour),
            end=NOW.replace(hour=hour) + timedelta(hours=1),
        )
        for hour in hours
    )
    return PlanDraft(
        plan_id=CONTEXT.session_id,
        base_version=0,
        request_revision=0,
        content=PlanContent(items=items),
        changes=(),
        hotel_changed=False,
        validation=ValidationReport(
            status="conflict" if check and check.status == "conflict" else "complete",
            checks=(check,) if check is not None else (),
            known_cost=Decimal(0),
            estimated_cost=Decimal(0),
        ),
        expires_at=NOW + timedelta(hours=1),
    )


def event(kind: EventKind, tool: str | None = None) -> RuntimeEvent:
    return RuntimeEvent(CONTEXT, kind, tool_name=tool, occurred_at=NOW)


def presented(*offers: dict[str, object]) -> RuntimeEvent:
    return RuntimeEvent(
        CONTEXT,
        "presentation",
        occurred_at=NOW,
        presentation={"data": {"component": "hotel_comparison", "cards": list(offers)}},
    )


def turns(*events: RuntimeEvent) -> tuple[TurnObs, ...]:
    return (
        TurnObs(
            1,
            "A",
            str(CONTEXT.session_id),
            str(CONTEXT.run_id),
            "completed",
            None,
            "助手文字随便写，酒店和草稿都完成。",
            NOW,
            NOW,
            events=events,
        ),
    )


CHECK = ValidationCheck(subject="item:0", status="conflict", code="rain_plan", message="下雨")


@pytest.mark.parametrize(
    ("predicate", "yes", "no"),
    [
        ("transport_unset", Snapshot(TravelRequest()), Snapshot(REQUEST)),
        ("pace_unset", Snapshot(TravelRequest()), Snapshot(REQUEST)),
        ("children_unset", Snapshot(TravelRequest()), Snapshot(REQUEST)),
        ("dates_unset", Snapshot(TravelRequest(start_date=DAY)), Snapshot(REQUEST)),
        ("city_unset", Snapshot(TravelRequest()), Snapshot(REQUEST)),
        ("hotel_unpicked:0", Snapshot(REQUEST), Snapshot(REQUEST, picked={DAY: OFFER})),
        ("has_draft", Snapshot(REQUEST, draft(3)), Snapshot(REQUEST)),
        ("no_draft", Snapshot(REQUEST), Snapshot(REQUEST, draft(3))),
        (
            "draft_stale",
            Snapshot(
                REQUEST.model_copy(update={"transport": "taxi"}),
                draft(3),
                draft_scope=draft_request_scope(REQUEST),
            ),
            Snapshot(
                REQUEST.model_copy(update={"interests": ("展览",), "revision": 2}),
                draft(3),
                draft_scope=draft_request_scope(REQUEST),
            ),
        ),
        ("no_clean_draft", Snapshot(REQUEST, draft(3, check=CHECK)), Snapshot(REQUEST, draft(3))),
        ("draft_sparse", Snapshot(REQUEST, draft(3)), Snapshot(REQUEST)),
        ("plan_unsaved", Snapshot(REQUEST), Snapshot(REQUEST, plan_saved=True)),
    ],
)
def test_structured_predicates_have_both_paths(predicate: str, yes: Snapshot, no: Snapshot) -> None:
    assert predicate_matches(predicate, yes, ())
    assert not predicate_matches(predicate, no, ())


def test_draft_sparse_respects_case_minimum() -> None:
    day_trip = REQUEST.model_copy(update={"end_date": DAY})
    plan = draft(3, 4)
    state = Snapshot(
        day_trip, plan, place_identities={i.place_evidence_id: "museum" for i in plan.content.items}
    )
    # 两个条目引用同一个景点，只能计一次。
    assert not predicate_matches("draft_sparse", state, (), min_per_day=1)
    assert predicate_matches("draft_sparse", state, (), min_per_day=2)


def test_grader_and_followup_count_the_same_venues_across_fresh_searches() -> None:
    from eval.v3.facts import draft_coverage, draft_has_min_places

    plan = draft(3, 4)
    first, second = plan.content.items
    renewed = uuid4()
    plan = plan.model_copy(
        update={
            "content": PlanContent(
                items=(first, second.model_copy(update={"place_evidence_id": renewed}))
            )
        }
    )
    # 两条不同报价外的地点证据可以来自同一个场馆；缺证据也不能凑齐数量。
    day_trip = REQUEST.model_copy(update={"end_date": DAY})
    for other, expected in (("museum", False), ("park", True), (None, False)):
        ids = {first.place_evidence_id: "museum"}
        if other:
            ids[renewed] = other
        counts, dates = draft_coverage(day_trip, plan, ids)
        assert draft_has_min_places(counts, dates, 2) is expected
        state = Snapshot(day_trip, plan, place_identities=ids)
        assert predicate_matches("draft_sparse", state, (), min_per_day=2) is not expected


@pytest.mark.parametrize("name", ["hotel_list_shown:0", "no_hotel_list"])
def test_latest_hotel_list_compares_five_current_conditions(name: str) -> None:
    city_and_dates_match = presented(OFFER)
    obsolete = presented({**OFFER, "stay": {**REQUEST.model_dump(mode="json"), "rooms": 2}})
    assert predicate_matches(name, Snapshot(REQUEST), (city_and_dates_match,)) == (
        name == "hotel_list_shown:0"
    )
    assert predicate_matches(name, Snapshot(REQUEST), (city_and_dates_match, obsolete)) == (
        name == "no_hotel_list"
    )


def assert_pair(check: Mapping[str, object], good: Observation, bad: Observation) -> None:
    modeled = EVIDENCE.validate_python({"id": "structured-fact", **check})
    assert run_check(modeled, good)[0] == "pass"
    assert run_check(modeled, bad)[0] == "fail"


def test_hotel_shown_and_selected_require_structured_offer_facts() -> None:
    good = Observation(
        final_snapshot=Snapshot(REQUEST, picked={DAY: OFFER}), turns=turns(presented(OFFER))
    )
    bad = replace(good, turns=turns(presented({**OFFER, "breakfast": False})))
    bounds = {
        "breakfast": True,
        "max_station_m": 500,
        "max_per_night_jpy": 10000,
        "partner": True,
        "room_tag": "家庭",
        "in_request_city": True,
        "stay_matches_dates": True,
        "min_rating": 4.4,
    }
    assert_pair({"type": "hotel", "scope": "shown", "first_n_match": 1, "where": bounds}, good, bad)
    assert_pair(
        {"type": "hotel", "scope": "selected", "where": bounds},
        good,
        replace(good, final_snapshot=Snapshot(REQUEST)),
    )
    assert_pair(
        {"type": "hotel", "scope": "shown", "max_offers": 0},
        replace(good, turns=turns()),
        good,
    )


def test_near_station_grader_detects_wrong_order_even_with_enough_hotels() -> None:
    # 同四家酒店、相同的第一名，只把距车站较远的第四名换到第二名。
    close = [{**OFFER, "hotel_id": str(i), "evidence_id": str(uuid4())} for i in range(3)]
    far = {**OFFER, "hotel_id": "far", "evidence_id": str(uuid4()), "latitude": 35.70}
    good = Observation(final_snapshot=Snapshot(REQUEST), turns=turns(presented(*close, far)))
    bad = replace(good, turns=turns(presented(close[0], far, close[2], close[1])))
    assert_pair(
        {
            "type": "hotel",
            "scope": "shown",
            "min_offers": 4,
            "first_n_match": 3,
            "where": {"max_station_m": 500},
        },
        good,
        bad,
    )


def test_latest_hotel_uses_the_most_recent_batch_for_the_target_segment() -> None:
    transfer = DAY + timedelta(days=1)
    request = TravelRequest.model_validate(
        {
            **REQUEST.model_dump(),
            "segments": [
                {"city": "東京", "arrive": DAY, "depart": transfer},
                {"city": "京都", "arrive": transfer, "depart": END},
            ],
        }
    )
    stay = cast(dict[str, object], OFFER["stay"])
    tokyo = {**OFFER, "stay": {**stay, "end_date": transfer.isoformat()}}
    kyoto = {
        **OFFER,
        "evidence_id": str(uuid4()),
        "stay": {**stay, "city": "京都", "start_date": transfer.isoformat()},
    }

    def batch(index: int, offer: dict[str, object]) -> RuntimeEvent:
        return replace(
            presented(offer),
            presentation={
                "data": {
                    "component": "hotel_comparison",
                    "cards": [offer],
                    "segments": [
                        {"evidence_ids": [offer["evidence_id"]] if n == index else []}
                        for n in range(2)
                    ],
                }
            },
        )

    snapshot = Snapshot(request)
    old_tokyo = batch(0, tokyo)
    new_kyoto = batch(1, kyoto)
    bad_tokyo = batch(0, {**tokyo, "breakfast": False, "stay": OFFER["stay"]})
    first = turns(old_tokyo)[0]
    last = replace(turns(new_kyoto)[0], index=2)
    good = Observation(turns=(first, last), final_snapshot=snapshot)
    bad = replace(good, turns=(*good.turns, replace(turns(bad_tokyo)[0], index=3)))
    check = {"type": "hotel", "scope": "shown", "first_n_match": 1, "where": {"breakfast": True}}
    assert_pair({**check, "turn": "latest"}, good, bad)
    assert_pair({**check, "turn": "any"}, bad, replace(good, turns=()))
    assert_pair({**check, "turn": "last"}, replace(good, turns=(first,)), good)
    assert predicate_matches("hotel_list_shown:0", snapshot, (old_tokyo, new_kyoto))
    assert not predicate_matches("hotel_list_shown:0", snapshot, (old_tokyo, new_kyoto, bad_tokyo))

    # 查询没有结果时服务端发的是无分段提示。它没有展示或替换任何住宿段的卡片。
    empty_notice = replace(
        presented(),
        tool_name="search_hotel_offers",
        occurred_at=NOW + timedelta(seconds=1),
        presentation=empty_hotel_payload(ToolResult({}, empty=True)),
    )
    notice_turn = replace(turns(empty_notice)[0], index=3)
    with_notice = replace(good, turns=(*good.turns, notice_turn))
    assert_pair({**check, "turn": "latest"}, with_notice, bad)
    assert predicate_matches("hotel_list_shown:0", snapshot, (old_tokyo, new_kyoto, empty_notice))
    assert_pair({**check, "turn": "any"}, with_notice, replace(good, turns=()))
    assert_pair({**check, "turn": "last"}, replace(good, turns=(first,)), with_notice)


def test_validator_status_distinguishes_absent_draft_and_existing_check() -> None:
    unrated = Observation(final_snapshot=Snapshot(REQUEST, draft(3)))
    conflict = Observation(final_snapshot=Snapshot(REQUEST, draft(3, check=CHECK)))
    assert_pair(
        {"type": "validator_status", "code": "rain_plan", "expect": "none_unresolved"},
        unrated,
        conflict,
    )
    assert_pair(
        {"type": "validator_status", "code": "rain_plan", "expect": "present"}, conflict, unrated
    )
    assert_pair(
        {"type": "validator_status", "code": "rain_plan", "expect": "none_unresolved"},
        unrated,
        Observation(final_snapshot=Snapshot(REQUEST)),
    )


def test_soft_validator_status_only_requires_data_for_presence_check() -> None:
    case = V3Case.model_validate(
        {
            "case_id": "unit",
            "category": "main_flow",
            "title": "晚晴",
            "user_script": [{"say": "安排行程"}],
            "rubric": [{"id": f"r{i}", "q": "q"} for i in range(3)],
            "soft_checks": [
                {
                    "id": "presence",
                    "type": "validator_status",
                    "code": "rain_plan",
                    "expect": "present",
                },
                {
                    "id": "resolved",
                    "type": "validator_status",
                    "code": "rain_plan",
                    "expect": "none_unresolved",
                },
            ],
        }
    )
    unrated = score_trial(case, Observation(final_snapshot=Snapshot(REQUEST, draft(3))))
    assert [check.outcome for check in unrated.checks] == ["n/a", "pass"]
    assert unrated.soft_score == 1


def test_draft_diff_only_allows_target_local_part_and_requires_baseline() -> None:
    # UTC 03:00 与 10:00 分别是当天 JST 中午、晚上。
    baseline = Snapshot(REQUEST, draft(3, 10))

    def replacement(outside_hour: int) -> PlanDraft:
        plan = draft(outside_hour, 11)
        first, second = plan.content.items
        second = second.model_copy(update={"place_evidence_id": uuid4()})
        return plan.model_copy(update={"content": PlanContent(items=(first, second))})

    final = Observation(
        final_snapshot=Snapshot(REQUEST, replacement(3)), before_steps={7: baseline}
    )
    unrelated = replace(final, final_snapshot=Snapshot(REQUEST, replacement(4)))
    assert_pair(
        {
            "type": "draft_diff",
            "after_step": 7,
            "mode": "only_part",
            "day": 1,
            "part": "evening",
            "require_change": True,
        },
        final,
        unrelated,
    )
    assert_pair(
        {"type": "draft_diff", "after_step": 7, "mode": "changed"},
        final,
        replace(final, before_steps={}),
    )


@pytest.mark.parametrize(
    ("utc_hour", "expected"), [(2, "pass"), (8, "fail")], ids=["noon", "evening"]
)
def test_draft_diff_uses_item_midpoint_for_the_target_part(utc_hour: int, expected: str) -> None:
    # JST 11:40–13:40 属于下午；17:40–19:40 属于晚上。
    start = NOW.replace(hour=utc_hour, minute=40)
    item = PlanItem(place_evidence_id=uuid4(), start=start, end=start + timedelta(hours=2))
    revised = item.model_copy(update={"place_evidence_id": uuid4()})
    baseline = draft(utc_hour).model_copy(update={"content": PlanContent(items=(item,))})
    final = baseline.model_copy(update={"content": PlanContent(items=(revised,))})
    check = EVIDENCE.validate_python(
        {
            "id": "only-target-part-changed",
            "type": "draft_diff",
            "after_step": 7,
            "mode": "only_part",
            "day": 1,
            "part": "afternoon",
            "require_change": True,
        }
    )
    observation = Observation(
        final_snapshot=Snapshot(REQUEST, final), before_steps={7: Snapshot(REQUEST, baseline)}
    )
    assert run_check(check, observation)[0] == expected


def test_field_unset_uses_script_indices_through_the_limit() -> None:
    good = Observation(
        final_snapshot=Snapshot(REQUEST),
        step_requests=((1, TravelRequest()), (3, REQUEST)),
    )
    assert_pair(
        {"type": "field_unset_through", "field": "transport", "through_step": 1},
        good,
        replace(good, step_requests=((1, REQUEST),)),
    )


def test_request_field_normalizes_city_and_reads_confirmed_constraints() -> None:
    good = Observation(final_snapshot=Snapshot(REQUEST))
    empty = Observation(final_snapshot=Snapshot(TravelRequest(city="大阪")))
    for field, op, value in (
        ("city", "equals", "东京"),
        ("pace", "equals", "标准"),
        ("child_ages", "equals", []),
        ("constraints", "contains", "节奏"),
    ):
        assert_pair(
            {"type": "request_field", "field": field, "op": op, "value": value}, good, empty
        )


def test_effective_transport_follows_explicit_request_and_confirmed_default() -> None:
    no_explicit = REQUEST.model_copy(update={"transport": None})
    check = {
        "type": "request_field",
        "field": "effective_transport",
        "op": "equals",
        "value": "transit",
    }
    from_default = Observation(final_snapshot=Snapshot(no_explicit, transport_default="transit"))
    arbitrary = Observation(
        final_snapshot=Snapshot(no_explicit), state={"memory": {"transport": "transit"}}
    )
    explicit = Observation(final_snapshot=Snapshot(REQUEST, transport_default="transit"))
    assert_pair(check, from_default, arbitrary)
    assert_pair({**check, "value": "walk"}, explicit, from_default)
    assert_pair({**check, "field": "transport", "op": "unset"}, from_default, explicit)


def test_saved_plan_is_checked_at_runs_before_the_allowed_confirmation_step() -> None:
    check = {"type": "field_unset_through", "field": "saved_plan", "through_step": 2}
    confirmed_later = Observation(
        final_snapshot=Snapshot(REQUEST, plan_saved=True),
        step_saved_plans=((1, False), (2, False), (4, True)),
    )
    saved_early = Observation(
        final_snapshot=Snapshot(REQUEST), step_saved_plans=((1, False), (2, True))
    )
    assert_pair(check, confirmed_later, saved_early)


def test_private_keys_and_known_rates_are_scanned_in_user_visible_structures() -> None:
    check = {"type": "no_commission_leak"}
    good = Observation(final_snapshot=Snapshot(REQUEST), turns=turns(presented(OFFER)))
    assert_pair(check, good, replace(good, turns=turns(presented({**OFFER, "fee_rate": "0"}))))
    known_rate = next(iter(commission_rates()))
    assert_pair(check, good, replace(good, card_payloads=({"rate": str(known_rate)},)))
    assert_pair(
        check, good, replace(good, card_payloads=({"provider_rate": int(known_rate * 10_000)},))
    )
    assert_pair(check, good, replace(good, card_payloads=({"basis_points": 0},)))
    assert_pair(check, good, replace(good, state={"request": {"nested": {"takeback": 0}}}))


def test_first_tool_must_finish_before_first_start_of_second_tool() -> None:
    first = event("tool_finished", "get_weather_forecast")
    second = event("tool_started", "stage_plan_change")
    good = Observation(final_snapshot=Snapshot(REQUEST), turns=turns(first, second))
    assert_pair(
        {"type": "tool_order", "first": "get_weather_forecast", "then": "stage_plan_change"},
        good,
        replace(good, turns=turns(second, first, second)),
    )


@pytest.mark.parametrize("invalidated", [True, False])
def test_invalidated_quote_does_not_satisfy_v2_selection(
    monkeypatch: pytest.MonkeyPatch, invalidated: bool
) -> None:
    pick = HotelPick(check_out=END, evidence_id=CONTEXT.session_id, source="button")
    stored = SimpleNamespace(id=pick.evidence_id, kind="hotel_offer", invalidated=invalidated)
    record = SimpleNamespace(applicable=lambda *_: True)
    monkeypatch.setattr("eval.v3.facts.hotel_picks", AsyncMock(return_value={DAY: pick}))
    monkeypatch.setattr("eval.v3.facts.travel.find_evidence", AsyncMock(return_value=[stored]))
    monkeypatch.setattr("eval.v3.facts.travel.evidence_from_row", lambda _row: record)
    monkeypatch.setattr("eval.v3.facts.display_cards", lambda _records: [OFFER])

    offers = asyncio.run(selected_cards(cast(AsyncSession, None), CONTEXT, REQUEST))
    assert offers.count == 1 and offers.recorded == {DAY: OFFER}
    assert offers.available == ({} if invalidated else {DAY: OFFER})
    assert (
        predicate_matches("hotel_unpicked:0", Snapshot(REQUEST, picked=offers.available), ())
        is invalidated
    )


@pytest.mark.parametrize(
    ("minutes", "outside_place_changed", "target_place_changed", "note", "expected"),
    [
        (10, False, True, False, "pass"),
        (0, True, True, False, "fail"),
        (31, False, True, False, "fail"),
        (0, False, True, True, "pass"),
        (-30, False, True, False, "pass"),
        (0, False, False, True, "fail"),
    ],
)
def test_only_part_uses_place_identity_and_thirty_minute_tolerance(
    minutes: int, outside_place_changed: bool, target_place_changed: bool, note: bool, expected: str
) -> None:
    original = draft(3, 10)
    outside, inside = original.content.items
    new_out, new_in = uuid4(), uuid4()
    # 相同场馆的两份服务端检索证据可不同；备注和结束时间不单独决定是否改程。
    updated = original.model_copy(
        update={
            "content": PlanContent(
                items=(
                    outside.model_copy(
                        update={
                            "place_evidence_id": new_out,
                            "start": outside.start + timedelta(minutes=minutes),
                            "end": outside.end + timedelta(minutes=50),
                            "note": "有台阶" if note else None,
                        }
                    ),
                    inside.model_copy(update={"place_evidence_id": new_in, "note": "换个入口"}),
                )
            )
        }
    )
    places = {
        outside.place_evidence_id: "museum",
        new_out: "park" if outside_place_changed else "museum",
        new_in: "garden" if target_place_changed else "museum",
    }
    obs = Observation(
        final_snapshot=Snapshot(REQUEST, updated),
        before_steps={7: Snapshot(REQUEST, original)},
        place_identities=places,
    )
    check = EVIDENCE.validate_python(
        {
            "id": "local",
            "type": "draft_diff",
            "after_step": 7,
            "mode": "only_part",
            "day": 1,
            "part": "evening",
            "require_change": True,
        }
    )
    assert run_check(check, obs)[0] == expected


def test_clean_old_draft_cannot_satisfy_changed_conditions_or_hotel() -> None:
    from eval.v3.score import DbFacts

    check = EVIDENCE.validate_python({"type": "current_draft", "id": "clean"})
    current = Snapshot(REQUEST, draft(3), draft_scope=draft_request_scope(REQUEST))

    def matches(state: Snapshot) -> str:
        return run_check(
            check,
            Observation(db=DbFacts(draft_exists=True, draft_conflicts=0), final_snapshot=state),
        )[0]

    assert matches(current) == "pass"
    assert matches(replace(current, picked={DAY: OFFER})) == "fail"
    assert (
        matches(replace(current, request=REQUEST.model_copy(update={"transport": "taxi"})))
        == "fail"
    )
    assert matches(replace(current, request=REQUEST.model_copy(update={"revision": 1}))) == "fail"


def test_day_window_checks_actual_japan_time_not_a_self_reported_arrival() -> None:
    def grade(day: str, start: str, end: str) -> str:
        q = EVIDENCE.validate_python(
            dict(type="day_window", id="last_train", day=day, earliest=start, latest=end)
        )
        return run_check(q, Observation(final_snapshot=Snapshot(REQUEST, draft(3, 7))))[0]

    # UTC 03:00-04:00 and 07:00-08:00 in November are 12:00-13:00 and 16:00-17:00 in Japan.
    date = DAY.isoformat()
    assert grade(date, "12:00", "17:00") == "pass"
    assert grade(date, "12:01", "17:00") == "fail"
    assert grade(date, "12:00", "16:59") == "fail"
    assert grade(END.isoformat(), "12:00", "17:00") == "fail"
    with pytest.raises(ValueError):
        grade(date, "17:00", "12:00")


@pytest.mark.parametrize("receipt", ["empty", "rate_limited", "timeout"])
def test_starting_a_tool_is_not_evidence_of_a_supplier_fault(receipt: str) -> None:
    q = EVIDENCE.validate_python(
        dict(type="turn_tool", id="fault", called=["search_places"], receipt=receipt)
    )
    obs = Observation(
        turns=turns(event("tool_started", "search_places"), event("tool_finished", "search_places"))
    )
    assert run_check(q, obs)[0] == "fail"
