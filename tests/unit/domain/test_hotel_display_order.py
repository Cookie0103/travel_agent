"""使用冻结口味的酒店展示顺序，预算均为每房晚 20,000 日元。"""

from backend.domain.hotel_ranking import display_order, explicit_priority


def card(price: int, minutes: int | None) -> dict[str, object]:
    return {
        "stay": {"city": "東京", "start_date": "2026-12-03", "end_date": "2026-12-04", "rooms": 1},
        "currency": "JPY",
        "total": str(price),
        "station_walk_minutes": minutes,
        "review_average": 4.2,
        "review_count": 100,
        "breakfast": True,
    }


def test_in_budget_balances_station_walk_and_price() -> None:
    cheap, close = card(16_000, 20), card(18_000, 5)
    assert display_order([cheap, close], 20_000) == [close, cheap]
    cheap, close = card(13_000, 7), card(19_000, 5)
    assert display_order([close, cheap], 20_000) == [cheap, close]


def test_explicit_price_beats_attraction_and_over_budget_follows_by_excess() -> None:
    cheap, close = card(16_000, 20), card(18_000, 5)
    assert display_order([close, cheap], 20_000, explicit_priority(["最便宜的排前面"])) == [
        cheap,
        close,
    ]
    above, far_above = card(21_000, 22), card(25_000, 1)
    assert display_order([far_above, above, cheap], 20_000) == [cheap, above, far_above]


def test_unknown_station_is_neutral_and_explicit_distance_prefers_known() -> None:
    absent, known = card(16_000, None), card(16_000, 8)
    assert display_order([absent, known], 20_000) == [absent, known]
    assert display_order([absent, known], 20_000, explicit_priority(["离车站近的先看"])) == [
        known,
        absent,
    ]


def test_explicit_direction_and_plain_price_sort_remain_authoritative() -> None:
    assert explicit_priority(["按价格排"]) == ("price",)
    assert explicit_priority(["请按价格排序从高到低"]) == ("price_desc",)
    assert explicit_priority(["评分从低到高"]) == ("rating_low",)
    cheap, expensive = card(12_000, 4), card(19_000, 8)
    assert display_order([cheap, expensive], 20_000, explicit_priority(["价格降序"])) == [
        expensive,
        cheap,
    ]


def test_sort_intent_tracks_hotel_scope_and_revocation() -> None:
    old = "按价格排"
    assert explicit_priority(["不要按价格排序，按默认推荐。", old]) == ()
    assert explicit_priority(["别按价格排了，改成评分高的优先", old]) == ("rating",)
    assert explicit_priority(["酒店不需要早餐但要按价格排"]) == ("price",)
    assert explicit_priority(["机票按价格排序，酒店给我推荐三家"]) == ()
    assert explicit_priority(["机票按价格排，酒店按评分从高到低"]) == ("rating",)
    assert explicit_priority(["酒店按价格排，评分高的优先"]) == ("price", "rating")
    assert explicit_priority(["酒店按价格排，还是恢复默认吧"]) == ()
    assert explicit_priority(["不用查机票，给我看看酒店", old]) == ("price",)
    assert explicit_priority(["不要早餐", old]) == ("price",)
    assert explicit_priority(["不要最便宜的", old]) == ()
    assert explicit_priority(["酒店按价格排序由高到低"]) == ("price_desc",)


def test_later_same_turn_sort_can_replace_a_revoked_direction() -> None:
    assert explicit_priority(["酒店不要按价格升序，改成价格降序"]) == ("price_desc",)
    assert explicit_priority(["机票改成最便宜的，酒店随便"]) == ()
    assert explicit_priority(["机票不要按价格排序，酒店要按价格排序"]) == ("price",)
    assert explicit_priority(["酒店按价格排，后来不按价格排了", "最便宜"]) == ()
    assert explicit_priority(["酒店不需要早餐，按价格排序", "含早餐"]) == ("price",)


def test_scope_and_ordinary_words_do_not_invert_priorities() -> None:
    assert explicit_priority(["酒店特别想要按价格排序"]) == ("price",)
    assert explicit_priority(["酒店别忘了按价格排序"]) == ("price",)
    assert explicit_priority(["机票帮我查查，按价格排序，酒店推荐三家"]) == ()
