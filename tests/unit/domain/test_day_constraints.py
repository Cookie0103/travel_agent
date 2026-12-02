"""逐日行政区和重复到访的日期从原话核对；候选和草稿共用地点证据。"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

from backend.domain.catalog import Place, PlaceSearchInput, search
from backend.domain.itinerary import ItineraryProposal, ValidationReport
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.domain.validator import sightseeing_checks, visit_checks
from backend.tools.grounding import grounded_fields
from tests.unit.domain.test_itinerary import item, place, record

D1 = date(2026, 12, 10)
D2 = date(2026, 12, 11)
TEXT = "12月10日落地上海，第一天去静安，第二天去黄浦"
DISTRICTS = [
    {"date": D1, "district": "静安", "source_quote": "第一天去静安"},
    {"date": D2, "district": "黄浦", "source_quote": "第二天去黄浦"},
]


def test_conversation_binds_each_district_to_its_own_date() -> None:
    for districts, ok in [
        (DISTRICTS, True),
        ([dict(DISTRICTS[0], date=D2), dict(DISTRICTS[1], date=D1)], False),
        ([dict(DISTRICTS[0], source_quote="静安")], False),
    ]:
        patch = ConversationRequestPatch.model_validate(
            {"expected_revision": 0, "set": {"start_date": D1, "day_districts": districts}}
        )
        verified = grounded_fields(patch, ("day_districts",), TEXT, today=D1)
        assert bool(verified) == ok


def test_search_and_visit_require_independent_matching_district() -> None:
    current = TravelRequest.model_validate({"city": "上海", "day_districts": DISTRICTS})
    base = place().model_dump() | {"city": "上海", "category": "museum"}
    places = [
        Place.model_validate(base | {"district": district, "field_sources": source})
        for district, source in [
            ("黄浦区", {"district": "synthetic:coordinate-replay"}),
            ("静安区", {"district": "synthetic:coordinate-replay"}),
            ("黄浦", {}),
        ]
    ]
    args = PlaceSearchInput(city="上海", visit_date=D2)
    rows = [p.model_dump(mode="json") for p in places]
    assert search(rows, args, district="黄浦") == rows[:1]
    for p, status in zip(places, ("verified", "conflict", "unknown"), strict=True):
        proposal = ItineraryProposal(
            expected_revision=0,
            items=(item(record(p), "2026-12-11T14:00+09:00", "2026-12-11T15:00+09:00"),),
        )
        assert [
            c.status for c in sightseeing_checks(current, proposal, [p]) if c.code == "day_district"
        ] == [status]


def test_explicit_disney_revisits_cover_only_requested_dates() -> None:
    text = "第一天和第二天各去一次迪士尼"
    rule = {"place_name": "迪士尼", "dates": [D1, D2], "source_quote": text}
    patch = ConversationRequestPatch.model_validate(
        {"expected_revision": 0, "set": {"repeat_visits": [rule]}}
    )
    current = TravelRequest.model_validate({"start_date": D1, "repeat_visits": [rule]})
    assert grounded_fields(patch, ("repeat_visits",), text, current, today=D1)
    assert not grounded_fields(
        patch,
        ("repeat_visits",),
        "第一天去迪士尼，第二天去博物馆",
        TravelRequest(start_date=D1),
        today=D1,
    )
    park = place().model_copy(update={"name": "迪士尼", "category": "theme_park"})
    items = tuple(
        item(record(park), f"2026-12-{n}T10:00+09:00", f"2026-12-{n}T12:00+09:00")
        for n in (10, 11, 13)
    )
    proposal = ItineraryProposal(expected_revision=0, items=items)
    conflicts = [
        c
        for c in sightseeing_checks(current, proposal, [park] * 3)
        if c.code == "repeated_place_warning"
    ]
    assert [c.subject for c in conflicts] == ["item:2"]
    for subset, expected in [
        (items[:1], ["day:2026-12-11"]),
        (items[2:], ["day:2026-12-10", "day:2026-12-11"]),
    ]:
        partial = proposal.model_copy(update={"items": subset})
        issues = sightseeing_checks(current, partial, [park])
        assert [c.subject for c in issues if c.code == "required_visit_missing"] == expected
    ids = tuple(uuid4() for _ in items)
    feedback = ValidationReport(
        status="conflict", known_cost=Decimal(0), estimated_cost=Decimal(0), checks=tuple(conflicts)
    ).feedback(ids)
    assert isinstance(feedback["checks"], list)
    assert [entry["item_id"] for entry in feedback["checks"]] == [str(ids[-1])]
    hotel = park.model_copy(update={"category": "hotel", "place_id": "fixture:park-hotel"})
    assert not [
        c
        for c in sightseeing_checks(current, proposal, [hotel] * 3)
        if c.code == "repeated_place_warning"
    ]


def test_alternatives_negation_and_partial_district_are_not_authority() -> None:
    current = TravelRequest(city="上海", start_date=D1)
    for sentence, district in (
        ("第一天去静安而不是黄浦", "黄浦"),
        ("第一天去黄浦或静安", "静安"),
        ("第一天去静安", "安"),
        ("第一天去静安", "区"),
    ):
        patch = ConversationRequestPatch.model_validate(
            {
                "expected_revision": 0,
                "set": {
                    "day_districts": [{"date": D1, "district": district, "source_quote": sentence}]
                },
            }
        )
        assert grounded_fields(patch, ("day_districts",), sentence, current, today=D1) == ()


def test_wrong_arrival_anchor_and_unrepresentable_visit_count_are_rejected() -> None:
    text = "12月10日落地上海，12月11日办理手续，第一天去静安"
    for wrong in (D2, D1.replace(year=2031)):
        patch = ConversationRequestPatch.model_validate(
            {
                "expected_revision": 0,
                "set": {"start_date": wrong, "day_districts": [dict(DISTRICTS[0], date=wrong)]},
            }
        )
        assert not grounded_fields(patch, ("day_districts",), text, today=D1)
    for text in (
        "第一天和第二天各去两次迪士尼",
        "第一天和第二天各去迪士尼和海洋馆中的一家",
        "第一天和第二天各去一次迪士尼乐园",
    ):
        rule = {"place_name": "迪士尼", "dates": [D1, D2], "source_quote": text}
        patch = ConversationRequestPatch.model_validate(
            {"expected_revision": 0, "set": {"repeat_visits": [rule]}}
        )
        assert not grounded_fields(
            patch, ("repeat_visits",), text, TravelRequest(start_date=D1), today=D1
        )


def test_shanghai_last_evening_uses_local_trip_date() -> None:
    venue = place().model_copy(update={"city": "上海", "opening_hours": "24/7"})
    trip = TravelRequest(city="上海", start_date=D1, end_date=D2)
    proposal = ItineraryProposal(
        expected_revision=0,
        items=(item(record(venue), "2026-12-11T23:00+08:00", "2026-12-11T23:50+08:00"),),
    )
    assert [c.status for c in visit_checks(trip, proposal, 0, venue) if c.code == "trip_dates"] == [
        "verified"
    ]
