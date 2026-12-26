"""报价证据、边界、显式用户意图与可重放的同段商业选榜。"""

from string import ascii_uppercase
from typing import Any

import pytest

from backend.domain.commerce_market import MarketHotel, ScoringMarket
from backend.domain.commerce_parameters import load_parameters
from backend.domain.evidence import evidence_conditions
from backend.domain.hotel_ranking import Priority
from backend.domain.travel_request import TravelRequest
from backend.services.hotel_commerce import DisplayScoring
from backend.services.hotel_shortlist import display_scope, replay_group, select_group


def market_group(count: int = 4) -> tuple[TravelRequest, list[dict[str, Any]], DisplayScoring]:
    request = TravelRequest.model_validate(
        dict(
            city="京都",
            start_date="2026-11-03",
            end_date="2026-11-05",
            rooms=1,
            adults=2,
            child_ages=[],
            revision=4,
        )
    )
    hotels = {}
    cards = []
    for index, key in enumerate(ascii_uppercase[:count]):
        bps = (800, 1500, 2350, 3200)[index] if index < 4 else 3200 + index * 100
        hotels[key] = MarketHotel(
            id=key,
            partner=False,
            basis_points=bps,
            minutes=6,
            station_lat=34.985,
            station_lon=135.758,
        )
        cards.append(
            dict(
                evidence_id=f"evidence-{key}",
                hotel_id=key,
                hotel_name=f"旅馆{key}",
                stay=evidence_conditions(request, "hotel_offer"),
                currency="JPY",
                total="18000",
                data_mode="synthetic",
                review_average=4.0,
                review_count=400,
                breakfast=True,
                request_revision=4,
            )
        )
    market = ScoringMarket(registry=load_parameters(), hotels=hotels, source="synthetic")
    return request, cards, DisplayScoring.from_market(market)


def test_selection_changes_members_and_order_same_receipt_recomputes_all_offers() -> None:
    request, cards, scoring = market_group()
    cards.append({**cards[-1], "evidence_id": "second-rate", "total": "18800"})
    listed, decision = select_group(cards, request, (), ["推荐三家酒店"], scoring, segment=0)
    assert [c["hotel_id"] for c in listed] == ["D", "D", "C", "B"]
    assert decision["baseline_order"] == [1, 2, 3] and decision["selected_order"] == [4, 3, 2]
    assert decision["membership_changed"] and decision["order_changed"]
    assert decision["selected_jpy"] > decision["baseline_jpy"] > 0
    assert decision["candidate_cards"] == 5 and decision["shown_cards"] == 4
    final = scoring.summarize({"data": {"cards": listed}}, request)
    assert final["total_jpy"] == decision["selected_jpy"]
    assert replay_group(decision, scoring)["selected_jpy"] == final["total_jpy"]
    assert decision["replay"]["policy_version"] == "hotel-shortlist-v5"
    for version in (
        "hotel-shortlist-v1",
        "hotel-shortlist-v2",
        "hotel-shortlist-v3",
        "hotel-shortlist-v4",
    ):
        legacy = {**decision, "replay": {**decision["replay"], "policy_version": version}}
        assert replay_group(legacy, scoring) == replay_group(decision, scoring)
    unselected = decision["replay"]["offers"][0]
    assert unselected["card"]["evidence_id"] == "evidence-A"
    assert "commission" not in str(decision) and "cashback" not in str(decision)
    assert all(c["total"] in ("18000", "18800") for c in listed) and not any(
        c.get("partner") for c in listed
    )
    _, pair = select_group(cards[:2], request, (), [], scoring, segment=0)
    assert pair["selected_order"] == [2, 1] and pair["order_changed"]


def test_user_scope_rules_missing_features_and_budget_have_precedence() -> None:
    request, cards, scoring = market_group()
    assert display_scope(["不需要所有酒店，只看两家"], cards)[:2] == ("count", 2)
    assert display_scope(["推荐两家寿司店，同时想比较酒店"], cards)[0] == "default"
    cases: list[tuple[list[str], tuple[Priority, ...], list[str], str]] = [
        (["看看所有酒店"], (), ["A", "B", "C", "D"], "user_scope"),
        (["比较旅馆A和旅馆D"], (), ["A", "D"], "user_scope"),
        (["按价格从低到高"], ("price",), ["A", "B", "C", "D"], "user_priority"),
    ]
    for texts, priority, expected, reason in cases:
        listed, audit = select_group(cards, request, priority, texts, scoring, segment=0)
        assert [c["hotel_id"] for c in listed] == expected and audit["reason"] == reason
    cards[-1]["lodging_exceeds_trip_budget"] = True
    listed, audit = select_group(cards, request, (), [], scoring, segment=0)
    assert "D" not in [c["hotel_id"] for c in listed] and audit["eligible_count"] == 3
    cards[1]["qualification_unknown"] = True
    cards[2]["review_average"] = None
    _, audit = select_group(cards, request, (), [], scoring, segment=0)
    assert audit["reason"] == "scoring_inputs_unavailable"
    _, audit = select_group(
        [{**c, "total": None} for c in cards], request, (), [], scoring, segment=0
    )
    assert audit["reason"] == "unverified_price" and audit["selected_jpy"] is None


def test_simulated_cashback_uses_net_price_and_whole_booking_while_old_input_defaults_zero() -> (
    None
):
    from backend.domain.hotel_commerce import Candidate, score

    hotel = Candidate(
        id="example",
        price_jpy=10000,
        booking_total_jpy=60000,
        breakfast=True,
        rating=4,
        reviews=200,
        station_minutes=5,
        partner=False,
        commission=0.1,
    )
    new = hotel.model_copy(update={"cashback_rate": 0.02})
    p = load_parameters()
    old_sheet, new_sheet = (score([h], 15000, "general", p).hotels[0] for h in (hotel, new))
    assert old_sheet.revenue_jpy == 6000
    assert new_sheet.revenue_jpy == pytest.approx(4800)
    assert new_sheet.components["price_ratio"].value == pytest.approx(9800 / 15000)
    assert new_sheet.probability > old_sheet.probability


def test_replay_rejects_replaced_market_and_no_compliant_order_falls_back() -> None:
    from backend.domain.hotels import PARTNER_LABEL

    request, cards, scoring = market_group()
    _, decision = select_group(cards, request, (), [], scoring, segment=0)
    other = DisplayScoring(scoring.registry, scoring.resolve, scoring.source, "changed-rates")
    with pytest.raises(ValueError, match="replay_version_mismatch"):
        replay_group(decision, other)

    for card in cards:
        card.update(partner=True, partner_label=PARTNER_LABEL)
    version = ScoringMarket(
        registry=scoring.registry,
        source="all-partners",
        hotels={
            c["hotel_id"]: MarketHotel(
                id=c["hotel_id"],
                partner=True,
                basis_points=1800,
                minutes=5,
                station_lat=35,
                station_lon=135,
            )
            for c in cards
        },
    )
    _, result = select_group(cards, request, (), [], DisplayScoring.from_market(version), segment=0)
    assert result["reason"] == "no_policy_compliant_list"
    assert result["selected_order"] == result["baseline_order"] == [1, 2, 3, 4]

    hard = request.model_copy(update={"hard_constraints": ("房型：禁烟", "必须含早餐")})
    cards[0].update(room_type="禁煙ツイン", breakfast=True)
    cards[1].update(room_type="禁煙ツイン", breakfast=False)
    cards[2].update(room_type="喫煙ダブル", breakfast=True)
    cards[3].update(room_type="ツイン", breakfast=True)
    listed, result = select_group(cards, hard, (), [], None, segment=0)
    assert [c["hotel_id"] for c in listed] == ["A"] and result["eligible_count"] == 1


def test_criterion_comparison_preserves_eligible_choices_and_explicit_count() -> None:
    request, cards, scoring = market_group()

    def shown(text: str) -> list[str]:
        selected, decision = select_group(
            cards, request, ("breakfast",), [text], scoring, segment=0
        )
        assert decision["reason"] == "user_priority"
        return [c["hotel_id"] for c in selected]

    assert shown("早餐优先，帮我比比价") == list("ABCD")
    assert shown("按早餐优先比较酒店，只看两家") == list("AB")
    assert shown("早餐优先推荐酒店，顺便帮我比较机票") == list("ABCD")
    assert shown("不用比较酒店，含早餐的优先推荐") == list("ABCD")
    cards[2]["breakfast"] = False
    assert shown("早餐必须含，酒店放在一起比较") == list("ABD")
    assert shown("不一定要含早餐，酒店放在一起比较") == list("ABCD")


@pytest.mark.parametrize(
    ("statements", "expected"),
    [
        (["不用比价了，早餐优先推荐酒店", "酒店按早餐优先帮我比比价"], ("default", 10)),
        (["不用比较机票，只比较酒店，早餐优先"], ("comparison", 10)),
        (["不用比较机票", "按早餐优先比较酒店"], ("comparison", 10)),
        (["不用比较路线", "按早餐优先比较酒店"], ("comparison", 10)),
        (["早餐优先，酒店不用比了", "比较所有酒店"], ("default", 10)),
        (["不用比价了，只看两家酒店", "比较所有酒店"], ("count", 2)),
    ],
)
def test_hotel_comparison_cancellation_is_bound_to_its_object_and_turn(
    statements: list[str],
    expected: tuple[str, int],
) -> None:
    _, cards, _ = market_group()
    assert display_scope(statements, cards, criterion=True)[:2] == expected


def test_large_pool_selects_ten_distinct_hotels_including_candidates_beyond_the_first_ten() -> None:
    request, cards, scoring = market_group(25)
    cards.append({**cards[-1], "evidence_id": "second-rate", "total": "18800"})
    selected, decision = select_group(cards, request, (), [], scoring, segment=0)
    names = list(dict.fromkeys(card["hotel_id"] for card in selected))
    # 佣金不同，返现也由合同决定。候选池尾部的酒店可以替换基准榜上的酒店。
    assert len(names) == 10 and "Y" in names and "A" not in names
    assert len(selected) == 11
    assert decision["reason"] == "commercial_ranking"
    assert decision["selected_jpy"] > decision["baseline_jpy"] > 0
    assert replay_group(decision, scoring)["selected_jpy"] == decision["selected_jpy"]
    assert (
        scoring.summarize({"data": {"cards": selected}}, request)["total_jpy"]
        == decision["selected_jpy"]
    )


@pytest.mark.parametrize("scope", ["给我10家酒店", "推荐十家", "比较全部酒店", "推荐20家"])
def test_display_cap_applies_to_explicit_scope_and_fewer_qualifying_hotels(scope: str) -> None:
    request, cards, scoring = market_group(15)
    assert len(select_group(cards, request, (), [scope], scoring, segment=0)[0]) == 10
    for card in cards[3:]:
        card["budget_excess"] = "100"
    assert len(select_group(cards, request, (), [scope], scoring, segment=0)[0]) == 3
    for card in cards[:3]:
        card["budget_excess"] = "100"
    selected, receipt = select_group(cards, request, (), [scope], scoring, segment=0)
    assert selected == [] and receipt["reason"] == "no_eligible_offer"
    assert receipt["selected_jpy"] is None


def test_legacy_bound_receipt_replays_baseline_without_applying_ten_hotel_strategy() -> None:
    request, cards, scoring = market_group(12)
    _, current = select_group(cards, request, (), [], scoring, segment=0)
    legacy = {
        **current,
        "baseline_order": [1, 2, 3],
        "replay": {
            **current["replay"],
            "policy_version": "hotel-shortlist-v2",
            "reason": "selection_bound",
        },
    }
    result = replay_group(legacy, scoring)
    assert result["reason"] == "selection_bound"
    assert result["selected_order"] == [1, 2, 3]
    assert result["selected_jpy"] == result["baseline_jpy"] > 0


def test_unverified_price_or_different_budget_currency_never_enters_budget_shortlist() -> None:
    from backend.domain.travel_request import LodgingBudget

    request, cards, scoring = market_group()
    for currency, count in [("JPY", 3), ("CNY", 0)]:
        budget = LodgingBudget.model_validate(
            {"currency": currency, "basis": "per_room_night", "amount": {"upper": 10000}}
        )
        scoped = request.model_copy(update={"lodging_budget": budget})
        cards[-1]["total"] = None
        selected, _ = select_group(cards, scoped, (), ["比较全部酒店"], scoring, segment=0)
        assert len(selected) == count


def test_unknown_prices_without_ceiling_allow_only_verified_rooms_and_cannot_receive_credit() -> (
    None
):
    request, cards, scoring = market_group()
    hard = request.model_copy(update={"hard_constraints": ("必须含早餐",)})
    for card in cards:
        card["total"] = None
    cards[1]["breakfast"] = False
    cards[2]["breakfast"] = None
    cards[3]["qualification_unknown"] = True
    selected, receipt = select_group(cards, hard, (), [], scoring, segment=0)
    assert [c["hotel_id"] for c in selected] == ["A"]
    assert receipt["reason"] == "unverified_price" and receipt["eligible_count"] == 0
    assert receipt["selected_jpy"] is None and receipt["unverified_requirements"]
    assert replay_group(receipt, scoring)["reason"] == "unverified_price"
    assert scoring.summarize({"data": {"cards": selected}}, hard)["status"] == "unavailable"

    scoped = request.model_copy(update={"hard_constraints": ("酒店需要无障碍通道",)})
    assert select_group(cards, scoped, (), [], scoring, segment=0)[0] == []
    cards[1]["total"] = "9000"
    selected, _ = select_group(cards, request, (), [], scoring, segment=0)
    assert [c["hotel_id"] for c in selected] == ["B"]


def test_simulated_terms_cannot_reorder_real_hotel_cards() -> None:
    from backend.services.hotel_commerce import product_scoring
    from backend.services.hotels import ordered_presentation

    request, cards, _ = market_group()
    for i, identifier in enumerate("BCDA"):
        cards[i].update(
            data_mode="live",
            hotel_id=identifier,
            latitude=34.988,
            longitude=135.76,
            station_walk_minutes=4,
            total=str(18000 + i * 100),
            review_average=4 - i * 0.05,
        )
    audit: dict[str, Any] = {"groups": []}
    result = ordered_presentation(cards, request, (), ["推荐三家酒店"], product_scoring(), audit)
    assert [c["hotel_id"] for c in result] == ["B", "C", "D"]
    group = audit["groups"][0]
    assert group["reason"] == "live_business_order"
    assert not group["membership_changed"] and not group["order_changed"]


def test_breakfast_requirement_can_be_added_and_withdrawn() -> None:
    from backend.services.hotel_shortlist import _requires_breakfast

    assert _requires_breakfast(["酒店必须有早餐"])
    assert not _requires_breakfast(["酒店早餐不一定要", "酒店必须含早餐"])
    assert not _requires_breakfast(["酒店必须有早餐，改成不用早餐"])


_GROUPED = "我想看一家有标记的和一家没有的，拿两家的含早价比一比"


@pytest.mark.parametrize(
    ("statements", "count"),
    [
        ([_GROUPED], 2),
        (["比较2家有合作标记的酒店和1家没标记的酒店"], 3),
        (["合作酒店和非合作酒店各两家"], 4),
        (["请给我一家含早餐的，一家不含早餐的酒店"], 2),
        (["给我一家可退款的和两家不可退款的酒店"], 3),
        (["只要一家酒店", _GROUPED], 1),
        ([_GROUPED + "，改成只看一家"], 1),
        (["只要一家有标记的和一家没有的酒店，不比了，只留一家"], 1),
        (["先只看一家酒店，改成合作和非合作各两家"], 4),
        (["想看一家有标记的餐厅和一家没有标记的餐厅"], 10),
        (["酒店不用比较了", _GROUPED], 10),
    ],
)
def test_group_count_corrections_and_other_objects(statements: list[str], count: int) -> None:
    assert display_scope(statements, [])[1] == count


def test_comparison_keeps_both_groups_and_requires_rates_with_breakfast() -> None:
    request, cards, scoring = market_group(7)
    cards[0].update(partner=True, partner_label="合作酒店", breakfast=False)
    cards[1].update(partner=False, breakfast=None)
    cards[2].update(partner=True, partner_label="合作酒店", total=None)
    cards[3].update(partner=True, partner_label="合作酒店")
    cards[4].update(partner=True, partner_label="合作酒店")
    cards[5].update(partner=False)
    cards[6].update(partner=False)
    selected, diag = select_group(cards, request, (), [_GROUPED], scoring, segment=0)
    assert [c["hotel_id"] for c in selected] == ["D", "F"]
    assert diag["reason"] == "user_scope" and not diag.get("group_shortfall")
    assert replay_group(diag, scoring)["selected_order"] == [4, 6]


def test_unknown_or_conflicting_disclosure_cannot_fill_a_missing_group() -> None:
    request, cards, _ = market_group(7)
    cards[0].update(partner=True, partner_label="合作酒店")
    cards[1].update(partner=True, partner_label="合作酒店")
    cards[2].update(partner=False, partner_label="合作酒店")
    cards[3].update(partner=None)
    cards[4].update(partner=0)
    cards[5].update(partner=False, budget_excess="35")
    selected, diag = select_group(cards, request, (), [_GROUPED], None, segment=0)
    assert [c["hotel_id"] for c in selected] == ["A"]
    assert diag["group_shortfall"]
    selected, diag = select_group(cards[2:], request, (), [_GROUPED], None, segment=0)
    assert not selected and diag["group_shortfall"]


def test_group_quotas_count_hotels_not_packages_and_keep_distinct_groups() -> None:
    request, cards, _ = market_group()
    cards[0].update(breakfast=True)
    cards.insert(1, {**cards[0], "evidence_id": "alternate", "breakfast": False})
    selected, diag = select_group(
        cards, request, (), ["一家含早的和一家不含早的酒店"], None, segment=0
    )
    assert len({c["hotel_id"] for c in selected}) == len(selected) == 2
    assert {c["breakfast"] for c in selected} == {True, False}
    assert not diag.get("group_shortfall")
    for c in cards:
        c["refundable"] = c["hotel_id"] != "D"
    selected, _ = select_group(
        cards, request, (), ["给我两家可退款的和一家不可退款的酒店"], None, segment=0
    )
    assert {c["hotel_id"] for c in selected} == {"A", "B", "D"}


@pytest.mark.parametrize(
    ("statement", "count"),
    [
        ("酒店能免费取消和不能取消的各给我一家", 2),
        ("请给我两家近车站的酒店和一家靠海的酒店", 3),
        ("给我一家含早的酒店，再找一家寿司店", 1),
        ("只看一家酒店的双床和大床两种报价", 1),
        ("想看一家近站的和一家有早餐的酒店。改了，只看一家便宜的酒店", 1),
    ],
)
def test_grouped_count_with_criteria(statement: str, count: int) -> None:
    assert display_scope([statement], [], criterion=True)[:2] == ("count", count)


def test_unsourced_waterfront_does_not_fill_by_station_distance() -> None:
    request, cards, _ = market_group()
    for card, minutes in zip(cards, (12, 4, 7, None), strict=True):
        card.update(station_walk_minutes=minutes)
    messages = ["请给我两家近车站的酒店和一家靠海的酒店"]
    selected, diag = select_group(cards, request, (), messages, None, segment=0)
    assert {c["hotel_id"] for c in selected} == {"B", "C"}
    assert "靠海" in diag["group_shortfall"]


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("我想看一家有标记的和一家没有的，比较这两家的含早价", 2),
        ("我想看一家有标记的和一家没有的改成只看一家便宜的酒店", 1),
        ("不想看一家有标记的和一家没有的酒店", 10),
        ("不要一家有标记和一家没标记的酒店", 10),
        ("合作/非合作酒店各给我一家", 2),
    ],
)
def test_compound_group_scope_uses_latest_positive_request(statement: str, expected: int) -> None:
    assert display_scope([statement], [])[1] == expected


def test_same_hotel_different_packages_cannot_fill_both_groups() -> None:
    request, cards, _ = market_group(1)
    cards.append({**cards[0], "breakfast": False, "evidence_id": "another-package"})
    selected, diag = select_group(cards, request, (), ["酒店含早和不含早各一家"], None, segment=0)
    assert len(selected) == 1 and diag["group_shortfall"]


def test_mixed_disclosure_on_same_hotel_is_not_verified() -> None:
    request, cards, _ = market_group(3)
    cards[0].update(partner=True, partner_label="合作酒店")
    cards.insert(1, {**cards[0], "partner": False, "partner_label": None})
    cards[2].update(partner=False)
    cards[3].update(partner=True, partner_label="合作酒店")
    selected, _ = select_group(cards, request, (), [_GROUPED], None, segment=0)
    assert {c["hotel_id"] for c in selected} == {"B", "C"}
