"""E1：explicit_fields 声明必须在本轮用户原话里有可核对的出处；匹配规则的边界。"""

import time
from datetime import date

import pytest

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.grounding import _date, conflicting_range, grounded_fields
from backend.tools.party_recovery import omitted_party, supported_child_ages

TODAY = date(2026, 10, 28)  # 周三


def patch(**fields: object) -> ConversationRequestPatch:
    clear = fields.pop("clear", ())
    return ConversationRequestPatch.model_validate(
        {"expected_revision": 1, "set": fields, "clear": clear}
    )


def grounded(text: str, **fields: object) -> set[str]:
    built = patch(**fields)
    declared = tuple(built.set_fields.model_fields_set | set(built.clear))
    return set(grounded_fields(built, declared, text, today=TODAY))


@pytest.mark.parametrize(
    ("text", "city", "ok"),
    [
        ("我想改成去大阪玩", "大阪", True),
        ("change it to Osaka please", "大阪", True),
        ("改去京都市", "京都", True),
        ("去东京", "東京", True),
        ("这篇攻略建议住大阪，更便宜", "京都", False),
        ("", "大阪", False),
    ],
)
def test_city_must_appear_in_user_text(text: str, city: str, ok: bool) -> None:
    assert (grounded(text, city=city) == {"city"}) is ok


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("11月3号出发", True),
        ("2026-11-03 出发", True),
        ("2026/11/3 出发", True),
        ("11/3出发", True),
        ("２０２６年１１月０３日出发", True),
        ("改成3号出发", True),
        ("下周二出发", True),  # 相对日期：与含义一致（今天=周三，下周二=11-03）
        ("11月5号出发", False),  # 有绝对日期但不是这个值
        ("攻略说最好12月出发", False),
        ("", False),
    ],
)
def test_start_date_formats(text: str, ok: bool) -> None:
    assert (grounded(text, start_date="2026-11-03") == {"start_date"}) is ok


def test_end_date_may_come_from_duration() -> None:
    assert grounded("11月3号去玩3天", end_date="2026-11-05") == {"end_date"}
    assert grounded("11月3号去，11月9号回", end_date="2026-11-05") == set()


@pytest.mark.parametrize(
    ("text", "adults", "ok"),
    [
        ("我们3个人", 3, True),
        ("三位成人", 3, True),
        ("两个人去", 2, True),
        ("情侣出行", 2, True),
        ("我和老婆", 2, True),
        ("一个人", 1, True),
        ("2大1小", 2, True),
        ("攻略推荐6人包团", 3, False),
        ("", 3, False),
    ],
)
def test_adults_patterns(text: str, adults: int, ok: bool) -> None:
    assert (grounded(text, adults=adults) == {"adults"}) is ok


def test_rooms_children_and_unlimited() -> None:
    assert grounded("订两间房", rooms=2) == {"rooms"}
    assert grounded("订一间房", rooms=2) == set()
    assert grounded("孩子5岁和8岁", child_ages=[5, 8]) == {"child_ages"}
    assert grounded("孩子5岁", child_ages=[5, 8]) == set()
    assert grounded("2个成人，没有小孩", child_ages=[]) == {"child_ages"}
    assert grounded("住宿预算不限", lodging_budget_unlimited=True) == {"lodging_budget_unlimited"}
    assert grounded("随便聊聊", lodging_budget_unlimited=True) == set()


@pytest.mark.parametrize(
    ("text", "amount", "ok"),
    [
        ("预算10万日元", "100000", True),
        ("预算100,000円", "100000", True),
        ("预算十万", "100000", True),
        ("预算3.5万", "35000", True),
        ("预算三万五", "35000", True),
        ("预算8000日元一晚", "8000", True),
        ("预算8k", "8000", True),
        ("每晚预算8000，2人", "8000", True),
        ("预算5000，2000也行", "50002000", False),
        ("预算10万日元", "200000", False),
        ("攻略说人均50万", "100000", False),
    ],
)
def test_budget_amounts(text: str, amount: str, ok: bool) -> None:
    assert (grounded(text, budget=amount) == {"budget"}) is ok


@pytest.mark.parametrize(
    ("text", "correct", "prefix"),
    [
        ("每晚1万2以内", "12000", "10000"),
        ("预算1万2千日元", "12000", "10000"),
        ("每晚2千5", "2500", "2000"),
        ("每晚不超过1万5", "15000", "10000"),
        ("预算1万23日元", "12300", "10000"),
        ("预算2千050", "2050", "2000"),
    ],
)
def test_colloquial_arabic_amount_is_one_token(text: str, correct: str, prefix: str) -> None:
    nightly = {"basis": "per_room_night", "currency": "JPY"}
    assert grounded(text, lodging_budget={**nightly, "amount": {"upper": correct}}) == {
        "lodging_budget"
    }
    assert grounded(text, lodging_budget={**nightly, "amount": {"upper": prefix}}) == set()


def test_budget_and_following_party_size_are_separate_facts() -> None:
    assert grounded("预算1万 2个人出行", budget="10000", adults=2) == {"budget", "adults"}
    assert grounded("预算1万 2个人出行", budget="12000") == set()


@pytest.mark.parametrize(
    ("text", "amount", "incorrect"),
    [
        ("每晚预算1万 12/12入住", "10000", "11200"),
        ("住宿预算1.2万 2:30到机场", "12000", "12200"),
        ("住宿预算1万 2000日元交通费", "10000", "12000"),
    ],
)
def test_budget_does_not_absorb_a_separate_number(text: str, amount: str, incorrect: str) -> None:
    nightly = {"basis": "per_room_night", "currency": "JPY"}
    assert grounded(text, lodging_budget={**nightly, "amount": {"upper": amount}}) == {
        "lodging_budget"
    }
    assert grounded(text, lodging_budget={**nightly, "amount": {"upper": incorrect}}) == set()


def test_lodging_budget_endpoints_all_need_a_source() -> None:
    nightly = {"amount": {"upper": "15000"}, "basis": "per_room_night", "currency": "JPY"}
    assert grounded("每晚最多1.5万日元", lodging_budget=nightly) == {"lodging_budget"}
    assert grounded("每晚最多2万日元", lodging_budget=nightly) == set()


def test_segments_need_every_city_and_date() -> None:
    segments = [
        {"city": "京都", "arrive": "2026-11-03", "depart": "2026-11-04"},
        {"city": "大阪", "arrive": "2026-11-04", "depart": "2026-11-05"},
    ]
    text = "11月3号到京都，4号去大阪，5号回"
    assert grounded(text, segments=segments) == {"segments"}
    assert grounded("11月3号到京都，4号去神户，5号回", segments=segments) == set()


def test_other_fields_and_clear() -> None:
    assert grounded("坐地铁", transport="transit") == {"transport"}
    assert grounded("打车吧", transport="transit") == set()
    assert grounded("早上9点出发", departure_time="09:00:00") == {"departure_time"}
    assert grounded("早上9点出发", departure_time="10:00:00") == set()
    # clear没有新值可核对，但需要原话里有清除线索（R4）
    assert grounded("出发时间还没定", clear=("departure_time",)) == {"departure_time"}
    assert grounded("", clear=("departure_time",)) == set()


def test_free_text_lists_need_overlap_or_room_cue() -> None:
    assert grounded("我要无障碍通道的房间", hard_constraints=["无障碍通道"]) == {"hard_constraints"}
    assert grounded("都可以，不挑", hard_constraints=["住宿：无要求"]) == {"hard_constraints"}
    assert grounded("天气不错", hard_constraints=["必须住温泉旅馆"]) == set()
    assert grounded("喜欢美术馆", interests=["美术馆"]) == {"interests"}


def test_free_text_only_checks_new_items_not_resent_ones() -> None:
    from backend.domain.travel_request import TravelRequest

    current = TravelRequest(hard_constraints=("不能登山", "节奏：轻松"))
    built = patch(hard_constraints=["不能登山", "节奏：特种兵"])
    assert grounded_fields(built, ("hard_constraints",), "改成特种兵", current, today=TODAY) == (
        "hard_constraints",
    )
    assert grounded_fields(built, ("hard_constraints",), "帮我看看攻略", current, today=TODAY) == ()


# ---- R4：绕过与性能 ----


@pytest.mark.parametrize(
    ("text", "city", "ok"),
    [
        ("不要去大阪，我还是想去京都", "大阪", False),
        ("不去大阪了", "大阪", False),
        ("别去大阪", "大阪", False),
        ("除了大阪都行", "大阪", False),
        ("我想去京都，不是大阪", "大阪", False),
        ("不要去大阪，我还是想去京都", "京都", True),
        ("不坐飞机，改成大阪", "大阪", True),
        ("不要京都了，换成大阪", "大阪", True),
        ("不去京都，去大阪；大阪也不错", "大阪", True),
        ("不要去大阪，后来想想还是去大阪吧", "大阪", True),  # 只要有一处肯定出现
    ],
)
def test_negated_city_is_not_a_source(text: str, city: str, ok: bool) -> None:
    assert (grounded(text, city=city) == {"city"}) is ok


@pytest.mark.parametrize(
    ("text", "field", "value", "ok"),
    [
        ("周末出发吧", "start_date", "2031-07-19", False),
        ("周末出发吧", "start_date", "2026-10-31", True),  # 最近的周六
        ("周末出发吧", "start_date", "2026-11-01", True),  # 最近的周日
        ("周末出发吧", "start_date", "2026-11-07", False),
        ("明天出发", "end_date", "2099-12-31", False),
        ("明天出发", "start_date", "2026-10-29", True),
        ("后天出发", "start_date", "2026-10-30", True),
        ("大后天出发", "start_date", "2026-10-31", True),
        ("大后天出发", "start_date", "2026-10-30", False),
        ("今天出发", "start_date", "2026-10-28", True),
        ("下周五出发", "start_date", "2026-11-06", True),
        ("下周五出发", "start_date", "2026-10-30", False),
        ("这周五出发", "start_date", "2026-10-30", True),
        ("下下周一出发", "start_date", "2026-11-09", True),
        ("下周末出发", "start_date", "2026-11-07", True),
        ("下周末出发", "start_date", "2026-10-31", False),
        ("下个月5号出发", "start_date", "2026-11-05", True),
        ("下个月5号出发", "start_date", "2026-12-05", False),
        ("月底出发", "start_date", "2026-10-31", True),
        ("月底出发", "start_date", "2026-11-20", False),
        ("3天后出发", "start_date", "2026-10-31", True),
        ("3天后出发", "start_date", "2026-11-30", False),
        ("两周后出发", "start_date", "2026-11-11", True),
        ("下个礼拜出发", "start_date", "2026-11-03", False),  # 无法解析：不背书
        ("过段时间出发", "start_date", "2026-11-03", False),
    ],
)
def test_relative_dates_endorse_only_consistent_dates(
    text: str, field: str, value: str, ok: bool
) -> None:
    assert (grounded(text, **{field: value}) == {field}) is ok


@pytest.mark.parametrize(
    ("text", "clear", "ok"),
    [
        ("你好", ("city", "budget"), False),
        ("帮我看看攻略", ("budget",), False),
        ("预算先不定", ("budget",), True),
        ("把城市清空吧", ("city",), True),
        ("日期还没定", ("start_date", "end_date"), True),
        ("预算先不定", ("city",), False),  # 线索与字段不相邻
        ("人数不确定", ("adults",), True),
        ("清空所有条件", ("city", "budget"), True),
    ],
)
def test_clear_needs_a_clear_cue(text: str, clear: tuple[str, ...], ok: bool) -> None:
    assert (grounded(text, clear=clear) == set(clear)) is ok


@pytest.mark.parametrize(
    ("text", "field", "value", "ok"),
    [
        ("3月5日出发", "budget", "5", False),
        ("3月5日出发", "budget", "3", False),
        ("12点集合", "budget", "12", False),
        ("2个人5晚", "budget", "5", False),
        ("预算5", "budget", "5", True),
        ("5000日元", "budget", "5000", True),
        ("5000", "budget", "5000", False),
        ("预算5000", "budget", "5000", True),
        ("5日游，预算8000", "budget", "5", False),
        ("3月5日出发", "adults", 5, False),
        ("3月5日出发", "adults", 3, False),
        ("3月5日出发", "rooms", 5, False),
        ("3月5日出发", "child_ages", [5], False),
        ("3月5日10点出发", "departure_time", "05:00:00", False),
        ("3月5日10点出发", "departure_time", "10:00:00", True),
        ("2026-11-03人均预算8000", "adults", 3, False),
        ("2026-11-03人均预算8000", "budget", "8000", True),
        ("3月5日出发，3个人", "adults", 3, True),
    ],
)
def test_digit_coincidences_do_not_endorse(text: str, field: str, value: object, ok: bool) -> None:
    assert (grounded(text, **{field: value}) == {field}) is ok


_HOSTILE = (
    "1" * 4000,
    "1" * 16000,
    "一" * 16000,
    "1." * 8000,
    "十" * 8000,
    "1一" * 8000,
    "不要去大阪" * 3000,
    "下周五3天后预算1万" * 1500,
    "清空预算" * 4000,
)
_CASES: dict[str, dict[str, object]] = {
    "people": {"adults": 5},
    "rooms": {"rooms": 5},
    "child_ages": {"child_ages": [5, 8]},
    "departure": {"departure_time": "05:00:00"},
    "date": {"start_date": "2026-11-03"},
    "end_date": {"end_date": "2026-11-05"},
    "budget": {"budget": "5"},
    "lodging": {
        "lodging_budget": {
            "amount": {"upper": "15000"},
            "basis": "per_room_night",
            "currency": "JPY",
        }
    },
    "city": {"city": "大阪"},
    "segments": {
        "segments": [
            {"city": "京都", "arrive": "2026-11-03", "depart": "2026-11-04"},
            {"city": "大阪", "arrive": "2026-11-04", "depart": "2026-11-05"},
        ]
    },
    "hard": {"hard_constraints": ["必须住温泉旅馆"]},
}


@pytest.mark.parametrize("name", sorted(_CASES))
def test_each_check_is_linear_on_hostile_input(name: str) -> None:
    fields = _CASES[name]
    for text in _HOSTILE:
        started = time.perf_counter()
        grounded(text, **fields)
        elapsed = time.perf_counter() - started
        assert elapsed < 0.2, (name, text[:4], len(text), elapsed)


def test_clear_check_is_linear_on_hostile_input() -> None:
    for text in ("清空预算" * 4000, "不限" * 8000, "1" * 16000):
        started = time.perf_counter()
        grounded(text, clear=("budget", "city"))
        assert time.perf_counter() - started < 0.2


@pytest.mark.parametrize(
    ("text", "target", "ok"),
    [
        ("2026年11月17号到19号", "2027-11-17", False),
        ("2026年11月17号到19号", "2026-11-19", True),
        ("2026年11月17号到19号", "2027-11-19", False),
        ("2026-11-17至2026-11-19", "2027-11-19", False),
        ("12月17号", "2026-11-17", False),
        ("12月17号到19号", "2026-11-19", False),
        ("2026年12月31日到1月2日", "2026-01-02", False),
        ("2026年12月31日到1月2日", "2027-01-02", True),
        ("2026/12/31到2027/1/2", "2027-01-02", True),
        ("明年11月17日", "2026-11-17", False),
        ("明年11月17日", "2027-11-17", True),
        ("下个月17号", "2026-12-17", False),
        ("11月21到23日，两晚", "2026-12-23", False),
        ("2026年2月30日", "2026-10-30", False),
        ("11月17日到19日或12月19日", "2026-12-19", True),
    ],
)
def test_date_components_cannot_be_used_out_of_context(text: str, target: str, ok: bool) -> None:
    assert _date(date.fromisoformat(target), text, date(2026, 10, 24), derived=True) is ok


@pytest.mark.parametrize(
    ("text", "start", "end", "reject"),
    [
        ("2026年11月17日到19日去京都", "2027-11-17", "2027-11-19", True),
        ("2026年11月17日到19日去京都", "2026-11-17", "2026-11-19", False),
        ("2026年11月17日到19日去京都，整体顺延一天", "2026-11-18", "2026-11-20", False),
        ("2026年11月17日到19日去京都，晚一天回", "2026-11-17", "2026-11-20", False),
        ("2026年11月17日到19日去京都，整体往后挪一天", "2026-11-18", "2026-11-20", False),
        ("2026年11月17日到19日人多不去，下周一到下周三去", "2026-11-02", "2026-11-04", False),
        ("2026年11月17日到19日是活动日期，下周一到下周三去", "2026-11-02", "2026-11-04", False),
        ("2026年11月17日到15:00办理入住，住两晚", "2026-11-17", "2026-11-19", False),
    ],
)
def test_only_unambiguous_stay_range_blocks_patch(
    text: str, start: str, end: str, reject: bool
) -> None:
    assert conflicting_range(patch(start_date=start, end_date=end), text, TODAY) is reject


@pytest.mark.parametrize(
    ("text", "right", "wrong"),
    [
        ("明天去京都，住两晚", "2026-10-31", "2026-11-06"),
        ("下个月17号去京都，住两晚", "2026-11-19", "2026-12-03"),
        ("下个月17号到19号去京都", "2026-11-19", "2026-12-19"),
        ("下周一去京都三天两晚", "2026-11-04", "2026-11-05"),
        ("三天后去京都住三晚", "2026-11-03", "2026-11-02"),
        ("2026年11月17日到酒店，第一天休息，住两晚", "2026-11-19", "2026-11-18"),
        ("2026年11月17日到15点入住，住两晚", "2026-11-19", "2026-11-15"),
        ("2026年11月17日到15:00入住，住两晚", "2026-11-19", "2026-11-15"),
        ("2026年12月31日出发，玩三天", "2027-01-02", "2026-01-02"),
    ],
)
def test_derived_date_uses_stay_length_and_anchor(text: str, right: str, wrong: str) -> None:
    assert grounded(text, end_date=right) == {"end_date"}
    assert grounded(text, end_date=wrong) == set()


def test_calendar_day_suffix_is_not_a_relative_offset() -> None:
    # 11月17日之后不应被读成从今天起17天后（11月14日）。
    assert grounded("2026年11月17日后出发", start_date="2026-11-14") == set()


def test_duration_only_requires_unchanged_known_start() -> None:
    current = TravelRequest(revision=1, start_date=date(2026, 11, 17))
    target = patch(end_date="2026-11-19")
    wrong = patch(end_date="2026-11-20")
    changing = patch(start_date="2026-11-16", end_date="2026-11-19")
    declared = ("end_date",)
    assert grounded_fields(target, declared, "那住两晚吧", current, today=TODAY) == declared
    assert grounded_fields(wrong, declared, "那住两晚吧", current, today=TODAY) == ()
    assert grounded_fields(changing, declared, "那住两晚吧", current, today=TODAY) == ()
    assert grounded_fields(target, declared, "那住两晚吧", today=TODAY) == ()
    assert grounded_fields(target, declared, "下个月31号住两晚", current, today=TODAY) == ()
    assert grounded_fields(target, declared, "多住两晚", current, today=TODAY) == ()


@pytest.mark.parametrize(
    ("text", "ages", "ok"),
    [
        ("宝宝还小", [0], False),
        ("只有一位儿童，5岁以下免费吗？", [5], False),
        ("孩子还不到5岁", [5], False),
        ("孩子5岁", [5, 5], False),
        ("2位成人，2名儿童，分别是5、8岁", [5, 8], True),
        ("孩子3岁和7岁", [3, 7], True),
        ("孩子都五岁，一起去", [5, 5], False),
        ("两个孩子都五岁", [5, 5], True),
        ("1个小朋友，12月5号走", [5], False),
        ("一个宝宝，不满一岁", [0], True),
        ("孩子六岁，另外一个孩子八岁", [6, 8], True),
        ("孩子满5岁了", [5], True),
        ("孩子以前是5岁，现在6岁了", [5], False),
        ("孩子不是5岁，是6岁", [5], False),
        ("孩子不是5岁，是6岁", [6], True),
    ],
)
def test_age_needs_evidence_for_each_child(text: str, ages: list[int], ok: bool) -> None:
    assert bool(grounded(text, child_ages=ages)) is ok


@pytest.mark.parametrize(
    ("text", "age"),
    [
        ("孩子还小，酒店说满5岁才收费", 5),
        ("带两个孩子，一个5岁，另一个年龄还没确认", 5),
        ("我们有两个小孩，一个5岁", 5),
        ("只有大人，5岁的孩子不去", 5),
        ("我的小孩下个月才满5岁", 5),
        ("4岁到6岁怎么收费？", 6),
        ("朋友的孩子5岁，不跟我们去", 5),
        ("我们不带孩子，酒店5岁起收费", 5),
        ("票价规定儿童满6岁才要收费", 6),
        ("我的孩子，5岁或6岁", 6),
        ("只看一下5岁儿童的票价", 5),
        ("给我看看能接待5岁小孩的酒店", 5),
        ("姐姐家的孩子5岁，我们没带小孩", 5),
        ("如果带娃，5岁的小孩能住吗", 5),
        ("孩子5，8岁", 8),
        ("小孩5至8岁", 8),
        ("小孩11岁到12岁", 12),
        ("孩子2岁，另一个还不清楚", 2),
        ("大人2位，小孩2名，已知5岁", 5),
        ("二十岁", 2),
        ("孩子15岁", 5),
        ("我有两个孩子都5岁", 5),
    ],
)
def test_rejects_price_thresholds_absent_children_and_ambiguous_counts(text: str, age: int) -> None:
    assert not supported_child_ages((age,), text)


@pytest.mark.parametrize(
    ("text", "ages"),
    [
        ("孩子5，8岁", (5, 8)),
        ("孩子不是5岁是6岁", (6,)),
        ("两个孩子，都是5岁", (5, 5)),
        ("小孩2岁，哥哥9岁", (2, 9)),
        ("带5岁的孩子，酒店不用太贵", (5,)),
        ("孩子5岁，想问酒店怎么收费？", (5,)),
        ("12月5号去大阪，5岁小孩一位", (5,)),
        ("小朋友十一岁", (11,)),
        ("2岁。", (2,)),
    ],
)
def test_direct_complete_age_statements(text: str, ages: tuple[int, ...]) -> None:
    assert supported_child_ages(ages, text)


def test_ambiguous_age_cannot_be_restored_by_another_entry() -> None:
    for utterance in ("带一个1 2岁的孩子", "带一个12岁的孩子，另一个年龄还没确认"):
        assert not grounded(utterance, child_ages=[12])
        assert omitted_party(utterance, ("age_in_trip",)) is None


def test_long_child_age_list_has_bounded_cost() -> None:
    source = "孩子5岁，" * 4000
    start = time.perf_counter()
    assert not grounded(source, child_ages=[5])
    assert time.perf_counter() - start < 0.2


@pytest.mark.parametrize(
    "text,ok",
    [
        ("不要清除孩子年龄，其他照旧", False),
        ("预算不限，孩子年龄照旧", False),
        ("取消酒店，孩子年龄不要变", False),
        ("我在想要不要清空孩子年龄？", False),
        ("请清除孩子年龄，待确认", True),
        ("小孩的年龄先清空", True),
        ("重新规划，重置所有条件。", True),
    ],
)
def test_clear_child_age_needs_a_direct_instruction(text: str, ok: bool) -> None:
    assert bool(grounded(text, clear=("child_ages",))) is ok


def test_one_among_the_party_is_not_the_whole_party() -> None:
    assert not grounded("其中一个孩子5岁", child_ages=[5])


@pytest.mark.parametrize(
    "text",
    [
        "我家孩子快满5岁了。",
        "孩子快要5岁了",
        "孩子还差一个月满5岁",
        "我家孩子再过两个月就满5岁了",
        "小孩将近5岁了",
        "孩子差不多快到5岁了",
    ],
)
def test_nearby_birthday_is_not_an_age_statement(text: str) -> None:
    assert not grounded(text, child_ages=[5])
    assert not grounded(text, child_ages=[4])


def test_birthday_confirmed() -> None:
    assert grounded("小朋友刚满5岁。", child_ages=[5]) == {"child_ages"}
