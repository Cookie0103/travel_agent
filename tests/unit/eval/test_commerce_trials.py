from backend.domain.evidence import evidence_conditions
from backend.domain.hotels import PARTNER_LABEL
from backend.domain.travel_request import TravelRequest, segment_request, trip_segments
from backend.services.hotel_commerce import DisplayScoring, product_scoring
from eval.commerce.parameters import REGISTRY, load_parameters
from eval.commerce.score import rescore
from eval.commerce.trials import evaluate, market, scoring_market
from eval.v3.report import commerce_summary


def test_trial_sheet_uses_displayed_hotel_and_failed_run_is_zero() -> None:
    identity, (hotel, _, _) = next(
        (key, entry) for key, entry in market().items() if not entry[2].partner
    )
    request = {
        "city": hotel.city,
        "start_date": "2026-11-01",
        "end_date": "2026-11-03",
        "rooms": 1,
        "adults": 2,
        "child_ages": [],
        "currency": "JPY",
    }
    original = {
        "hotel_id": identity,
        "stay": request,
        "partner": False,
        "partner_label": None,
        "currency": "JPY",
        "total": "24000",
        "review_average": 4,
        "review_count": 44,
        "breakfast": True,
    }
    presentations = [{"turn": 3, "cards": [original]}]
    params = load_parameters()
    older = [
        {"turn": 1, "cards": [{**original, "stay": {**request, "end_date": "2026-11-04"}}]},
        {"turn": 2, "cards": [{**original, "stay": {**request, "adults": 1}}]},
    ]
    good = evaluate([*older, *presentations], request, params)
    assert [group["turn"] for group in good["groups"]] == [3]
    rejected = evaluate(presentations, request, params, ("draft_conflict",))
    assert good["passed"] and good["total_jpy"] > 0 and rescore(good, params) == good["total_jpy"]
    assert not rejected["passed"] and rejected["total_jpy"] == 0 and not rejected["groups"]
    summary = commerce_summary([{"commerce": good}, {"commerce": rejected}])
    assert summary and summary["rule_pass_rate"] == 0.5
    assert summary["expected_score_jpy"] == good["total_jpy"] / 2
    original["partner_label"] = PARTNER_LABEL
    assert evaluate(presentations, request, params)["violations"] == ["partner_disclosure"]


def test_live_number_and_two_stays_match_replay_using_the_actual_display_order() -> None:
    request = TravelRequest.model_validate(
        {
            "city": "京都",
            "start_date": "2026-11-01",
            "end_date": "2026-11-04",
            "rooms": 1,
            "adults": 2,
            "child_ages": [5],
            "revision": 2,
            "segments": [
                {"city": "京都", "arrive": "2026-11-01", "depart": "2026-11-03"},
                {"city": "大阪", "arrive": "2026-11-03", "depart": "2026-11-04"},
            ],
            "lodging_budget": {"amount": {"upper": "45000"}, "basis": "total", "currency": "JPY"},
        }
    )
    cards = []
    for i, seg in enumerate(trip_segments(request)):
        stay = evidence_conditions(segment_request(request, seg), "hotel_offer")
        cards.extend(
            [
                {
                    "stay": stay,
                    "hotel_id": str(100 + j),
                    "total": str(9000 + 2000 * j),
                    "currency": "JPY",
                    "data_mode": "live",
                    "request_revision": 2,
                    "review_average": 4.5,
                    "review_count": 110,
                    "breakfast": True,
                    "latitude": (34.985 + i * -0.28),
                    "longitude": (135.758 - i * 0.26),
                }
                for j in (1, 0)
            ]
        )
    shown = {"component": "hotel_comparison", "cards": cards}
    scoring = product_scoring()
    online = scoring.summarize({"data": shown}, request)
    replay = evaluate(
        [shown], request.model_dump(mode="json"), scoring.registry, current_terms=True
    )
    assert online["status"] == "scored" and online["source"] == "live-simulated-v1"
    assert replay["total_jpy"] > 0 and online["total_jpy"] == replay["total_jpy"]
    assert len(replay["groups"]) == 2
    for group in replay["groups"]:
        assert group["budget_jpy"] == 15000 and group["persona"] == "family"
        assert [hotel["id"] for hotel in group["inputs"]] == ["live:101", "live:100"]
    reverse = scoring.summarize({"data": {**shown, "cards": list(reversed(cards))}}, request)
    assert reverse["total_jpy"] != online["total_jpy"]
    unknown = scoring.summarize({"data": {"cards": [{**cards[0], "total": None}]}}, request)
    assert unknown["reasons"] == ["price_unverified"] and unknown["total_jpy"] is None
    stale = scoring.summarize({"data": shown}, request.model_copy(update={"revision": 3}))
    assert stale["reasons"] == ["request_revision_mismatch"] and stale["total_jpy"] is None


def test_isolated_market_uses_injected_snapshot_and_parameter_version() -> None:
    key, (hotel, station, rate) = next(
        (key, item) for key, item in market().items() if not item[2].partner
    )
    custom = {key: (hotel, station, rate.model_copy(update={"basis_points": 800}))}
    registry = load_parameters(REGISTRY.with_name("parameters-rakuten-v1.json"))
    scoring = DisplayScoring.from_market(scoring_market(custom, registry, "rakuten-local"))
    request = TravelRequest.model_validate(
        {
            "city": hotel.city,
            "start_date": "2026-11-01",
            "end_date": "2026-11-03",
            "rooms": 1,
            "adults": 2,
            "child_ages": [],
        }
    )
    card = {
        "hotel_id": key,
        "request_revision": 0,
        "data_mode": "synthetic",
        "currency": "JPY",
        "total": "24000",
        "review_average": 4,
        "review_count": 15,
        "breakfast": True,
        "stay": evidence_conditions(request, "hotel_offer"),
    }
    data = {"cards": [card]}
    online = scoring.summarize({"data": data}, request)
    replay = evaluate(
        [data], request.model_dump(mode="json"), registry, private_rates=custom, current_terms=True
    )
    assert online["parameter_version"] == registry.version and online["source"] == "rakuten-local"
    assert replay["groups"][0]["inputs"][0]["commission"] == 0.08
    assert online["status"] == "scored" and online["total_jpy"] == replay["total_jpy"]


def test_frozen_replay_uses_frozen_id_even_for_an_old_live_card() -> None:
    from backend.domain.hotel_terms import simulated_terms

    key, (hotel, _, _) = next(
        (k, item)
        for k, item in market().items()
        if not item[2].partner and simulated_terms(f"live:{k}").cashback_basis_points > 0
    )
    request = TravelRequest.model_validate(
        dict(
            city=hotel.city,
            start_date="2026-11-03",
            end_date="2026-11-05",
            rooms=1,
            adults=2,
            child_ages=[],
        )
    )
    card = {
        "hotel_id": key,
        "stay": evidence_conditions(request, "hotel_offer"),
        "data_mode": "live",
        "currency": "JPY",
        "total": "18000",
        "review_average": 4,
        "review_count": 120,
        "breakfast": True,
        "latitude": hotel.latitude,
        "longitude": hotel.longitude,
    }
    args = ([{"cards": [card]}], request.model_dump(mode="json"), load_parameters())
    historical = evaluate(*args)
    current = evaluate(*args, current_terms=True)
    frozen_hotel = historical["groups"][0]["inputs"][0]
    current_hotel = current["groups"][0]["inputs"][0]
    assert historical["terms_version"] == "frozen-commission-v1"
    assert frozen_hotel["id"] == hotel.hotel_id and frozen_hotel.get("cashback_rate", 0) == 0
    assert current_hotel["id"] == f"live:{key}" and current_hotel["cashback_rate"] > 0
