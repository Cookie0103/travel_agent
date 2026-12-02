"""同一句话中限定范围的位置、时段边界和明确不应推断的情形。"""

from uuid import uuid4

import pytest

from backend.domain.itinerary import ItineraryProposal
from backend.domain.itinerary_revision import edit_scope_check, limited_edit_target
from tests.unit.domain.test_itinerary import item, place, record, request


@pytest.mark.parametrize(
    ("text", "target"),
    [
        ("第二天下午那个景点我想换成室内的博物馆，其他都不要动。", "第二天下午"),
        ("第三天晚上的晚餐想吃拉面，换一家就行，别的不动。", "第三天晚上晚餐"),
        ("第二天下午换个能坐下来歇歇的地方（比如咖啡馆或庭园），别的都保持。", "第二天下午"),
        ("第一天下午想去个室内能玩的地方，比如水族馆，其他不要动。", "第一天下午"),
        ("第一天上午想改博物馆，其余照旧", "第一天上午"),
        ("把第二天下午的公园换成室内活动", "第二天下午"),
        ("仅改第二天下午", "第二天下午"),
        ("只把12月6号那个景点换成一个庭园", "12月6号"),
        ("第二天的那顿饭换一家，别的不变", "第二天那顿饭"),
        ("把晚饭换成拉面", "晚餐"),
        ("只换那顿饭", "那顿饭"),
        ("酒店换一家，其余照旧", "酒店"),
        ("11月3日上午改去公园，别的都不要动", "11月3日上午"),
        ("我想把整个行程重新排一下", None),
        ("第二天下午是什么安排？", None),
        ("其他都不要动是什么意思？", None),
        ("第二天的景点和第三天的酒店都重新安排", None),
    ],
)
def test_limited_edit_phrasings(text: str, target: str | None) -> None:
    assert limited_edit_target(text) == target


def test_noon_crossing_item_uses_its_midpoint() -> None:
    current = request()
    source = record(place(), current)
    midday = item(source, "2026-11-04T11:30+09:00", "2026-11-04T12:30+09:00")
    before = ItineraryProposal(expected_revision=current.revision, items=(midday,))
    after = before.model_copy(
        update={"items": (midday.model_copy(update={"place_evidence_id": uuid4()}),)}
    )
    check = edit_scope_check("只改第二天下午", current, before, after, {})
    assert check and check.status == "verified"


def test_shanghai_venue_closes_on_shanghai_clock() -> None:
    from datetime import datetime

    from backend.domain.regional_rules import place_opening_state

    venue = place().model_copy(update={"city": "上海", "opening_hours": "Mo-Su 09:00-18:00"})
    assert (
        place_opening_state(
            venue,
            datetime.fromisoformat("2026-12-11T17:00+08:00"),
            datetime.fromisoformat("2026-12-11T18:00+08:00"),
        )
        == "open"
    )
