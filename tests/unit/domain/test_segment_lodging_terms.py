"""同城两段的报价按对应房晚核实，偏好与预算各自独立。"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from backend.domain.conversation import task_missing
from backend.domain.hotel_recovery import HotelSearchDiagnostics, evaluate
from backend.domain.hotels import quote
from backend.domain.travel_request import TravelRequest, segment_request
from backend.providers.hotel_fixture import load_rates


def cap(upper: int) -> dict[str, object]:
    return {"currency": "JPY", "basis": "per_room_night", "amount": {"upper": upper}}


def test_split_stay_keeps_global_fallback_and_explicit_unlimited() -> None:
    trip = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": "2028-12-01",
            "end_date": "2028-12-06",
            "adults": 2,
            "rooms": 1,
            "child_ages": [],
            "lodging_budget": cap(18000),
            "segments": [
                {
                    "city": "京都",
                    "arrive": "2028-12-01",
                    "depart": "2028-12-04",
                    "lodging_budget": cap(20000),
                },
                {
                    "city": "京都",
                    "arrive": "2028-12-04",
                    "depart": "2028-12-06",
                    "lodging_preference": "住好一点",
                },
            ],
        }
    )
    assert trip.segments
    first, second = trip.segments
    assert segment_request(trip, first).lodging_budget == first.lodging_budget
    assert segment_request(trip, second).lodging_budget == trip.lodging_budget
    unlimited = second.model_copy(update={"lodging_budget_unlimited": True})
    assert segment_request(trip, unlimited).lodging_budget is None
    assert segment_request(trip, unlimited).lodging_budget_unlimited
    local_only = trip.model_copy(update={"segments": (first, unlimited), "lodging_budget": None})
    assert "lodging_budget" not in task_missing(local_only, "itinerary")


def test_peak_night_over_cap_despite_affordable_mean_and_unknown_night() -> None:
    trip = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": "2028-12-02",
            "end_date": "2028-12-05",
            "adults": 2,
            "rooms": 1,
            "child_ages": [],
            "lodging_budget": cap(20000),
        }
    )
    rates, _ = load_rates()
    rate = rates[0].model_copy(
        update={
            "base_per_room_night": Decimal(14000),
            "weekend_surcharge": Decimal(7000),
            "tax_per_room_night": Decimal(1000),
            "fee_per_room_night": Decimal(0),
        }
    )
    offer = quote(rate, trip, datetime.now(UTC))
    assert offer and offer.total == Decimal(59000)
    assert offer.card(trip)["lodging_exceeds_lodging_budget"] is True
    diag = HotelSearchDiagnostics()
    evaluate((offer,), trip, diag, limit=5)
    assert (diag.in_budget, diag.over_budget) == (0, 1)
    # 旧的多晚报价：只有总额时，低均价不能证明逐晚上限。
    legacy = offer.model_copy(update={"display_details": None})
    assert legacy.card(trip)["lodging_exceeds_lodging_budget"] is None


def test_followup_scope_binds_amounts_and_preferences_to_separate_clauses() -> None:
    from datetime import date

    import pytest

    from backend.domain.travel_request import ConversationRequestPatch
    from backend.tools.grounding import scoped_lodging_patch

    stays = [
        {"city": "京都", "arrive": "2028-12-01", "depart": "2028-12-04"},
        {"city": "京都", "arrive": "2028-12-04", "depart": "2028-12-06"},
    ]
    trip = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": stays[0]["arrive"],
            "end_date": stays[1]["depart"],
            "segments": stays,
        }
    )

    def change(first: dict[str, object], second: dict[str, object]) -> ConversationRequestPatch:
        return ConversationRequestPatch.model_validate(
            {
                "expected_revision": 0,
                "set": {"segments": [stays[0] | first, stays[1] | second]},
                "explicit_fields": ["segments"],
            }
        )

    text = "前三晚每间每晚最多两万日元，后两晚想住好一点"
    scoped_lodging_patch(
        change({"lodging_budget": cap(20000)}, {"lodging_preference": "住好一点"}),
        trip,
        text,
        "",
        date(2028, 1, 1),
    )
    for invalid in [
        change({}, {"lodging_budget": cap(20000)}),
        change({}, {"lodging_budget_unlimited": True}),
        change({"lodging_preference": "住好一点"}, {}),
    ]:
        with pytest.raises(ValueError):
            scoped_lodging_patch(invalid, trip, text, "", date(2028, 1, 1))
    patch = change({}, {"lodging_budget_unlimited": True})
    scoped_lodging_patch(patch, trip, "不限", "后两晚每间每晚上限多少？", date(2028, 1, 1))
    with pytest.raises(ValueError):
        scoped_lodging_patch(patch, trip, "不限", "前三晚每间每晚上限多少？", date(2028, 1, 1))


def test_fixture_chat_updates_only_named_stays_and_can_answer_one_segment() -> None:
    from datetime import date

    from backend.agent.fixture_conditions import fixture_patch

    trip = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": "2028-12-01",
            "end_date": "2028-12-06",
            "segments": [
                {"city": "京都", "arrive": "2028-12-01", "depart": "2028-12-04"},
                {"city": "京都", "arrive": "2028-12-04", "depart": "2028-12-06"},
            ],
        }
    )
    result = fixture_patch("前三晚每间每晚最多两万日元，后两晚想住好一点", trip, date(2028, 1, 1))
    fields = result["set"]
    assert isinstance(fields, dict) and list(fields) == ["segments"]
    assert fields["segments"][0]["lodging_budget"]["amount"]["upper"] == "20000"
    assert fields["segments"][1]["lodging_preference"] == "住好一点"
    assert "lodging_budget_unlimited" not in fields["segments"][1]
    result = fixture_patch("前三晚住经济型、后两晚住好一点", trip, date(2028, 1, 1))
    fields = result["set"]
    assert isinstance(fields, dict)
    assert [s["lodging_preference"] for s in fields["segments"]] == ["经济型", "住好一点"]
    assert all("lodging_budget" not in s for s in fields["segments"])


@pytest.mark.parametrize(
    ("text", "wrong"),
    [
        ("后两晚不要改成不限", {"lodging_budget_unlimited": True}),
        ("后两晚每晚最多20000美元", {"lodging_budget": cap(20000)}),
        ("后两晚两晚总共20000日元", {"lodging_budget": cap(20000)}),
    ],
)
def test_scope_rejects_negation_currency_or_wrong_price_basis(
    text: str, wrong: dict[str, object]
) -> None:
    from datetime import date

    from backend.domain.travel_request import ConversationRequestPatch
    from backend.tools.grounding import scoped_lodging_patch

    stays = [
        {"city": "京都", "arrive": "2028-12-01", "depart": "2028-12-04"},
        {"city": "京都", "arrive": "2028-12-04", "depart": "2028-12-06"},
    ]
    trip = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": stays[0]["arrive"],
            "end_date": stays[1]["depart"],
            "segments": stays,
        }
    )
    patch = ConversationRequestPatch.model_validate(
        {"expected_revision": 0, "set": {"segments": [stays[0], stays[1] | wrong]}}
    )
    with pytest.raises(ValueError):
        scoped_lodging_patch(patch, trip, text, "", date(2028, 1, 1))


def test_explicit_segment_override_does_not_create_trip_wide_budget_conflict() -> None:
    from backend.domain.travel_request import lodging_budget_relation

    trip = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": "2028-12-01",
            "end_date": "2028-12-06",
            "rooms": 1,
            "budget": 70000,
            "lodging_budget": {
                "basis": "per_room_night",
                "currency": "JPY",
                "amount": {"lower": 20000, "upper": 20000},
            },
            "segments": [
                {"city": "京都", "arrive": "2028-12-01", "depart": "2028-12-04"},
                {
                    "city": "京都",
                    "arrive": "2028-12-04",
                    "depart": "2028-12-06",
                    "lodging_budget_unlimited": True,
                },
            ],
        }
    )
    relation = lodging_budget_relation(trip)
    assert relation.status == "unknown"
    assert relation.total_lower == Decimal(60000) and relation.total_upper is None


def test_short_price_answer_uses_previous_segments_budget_question_only() -> None:
    from datetime import date

    from backend.domain.travel_request import ConversationRequestPatch
    from backend.tools.grounding import scoped_lodging_patch

    stays = [
        {"city": "京都", "arrive": "2028-12-01", "depart": "2028-12-04"},
        {"city": "京都", "arrive": "2028-12-04", "depart": "2028-12-06"},
    ]
    trip = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": stays[0]["arrive"],
            "end_date": stays[1]["depart"],
            "segments": stays,
        }
    )

    def patch(value: dict[str, object]) -> ConversationRequestPatch:
        return ConversationRequestPatch.model_validate(
            {"expected_revision": 0, "set": {"segments": [stays[0], stays[1] | value]}}
        )

    changed = patch({"lodging_budget": cap(21000)})
    scoped_lodging_patch(
        changed, trip, "21000", "后两晚每房每晚的预算上限是多少日元？", date(2028, 1, 1)
    )
    for text, question in (("不限", "后两晚需要什么床型？"), ("后两晚床型不限", "")):
        with pytest.raises(ValueError):
            scoped_lodging_patch(
                patch({"lodging_budget_unlimited": True}), trip, text, question, date(2028, 1, 1)
            )
