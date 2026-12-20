"""日期差异只能作为一次确认的候选。"""

from datetime import date

import pytest

from backend.domain.travel_request import TripSegment
from backend.tools.stay_delta import DeltaInput, matches_delta

FIRST = TripSegment(city="福冈", arrive=date(2027, 3, 2), depart=date(2027, 3, 9))
LAST = TripSegment(city="长崎", arrive=date(2027, 3, 9), depart=date(2027, 3, 15))
CHANGE = DeltaInput(
    mode="prepare",
    boundary="transfer",
    expected_revision=7,
    previous_day="2027-03-09",
    day="2027-03-10",
)
BASE = "请把原来3月9日从福冈去长崎的换城日推迟到3月10日"


@pytest.mark.parametrize(
    "extra",
    [
        "。景点先不排，先别订票。",
        "，别动订单。",
        "。行程头尾都别动。",
        "，入住福冈不变。",
        "，这次不查价格。",
    ],
)
def test_targeted_one_boundary(extra: str) -> None:
    assert matches_delta(BASE + extra, CHANGE, FIRST, LAST)
    assert matches_delta("改一下行程，福冈多住一晚，10号再去长崎。", CHANGE, FIRST, LAST)
    assert matches_delta(
        "如果10号换城，帮我算算。", CHANGE.model_copy(update={"mode": "quote"}), FIRST, LAST
    )


@pytest.mark.parametrize(
    "suffix",
    [
        "，还是按原计划。",
        "。换城日照旧",
        "。请取消。",
        "。别动订单和行程。",
        "。我撤回上一个决定。",
        "。再改到11号。",
        "，先别改行程",
        "。这是我给旅行社的留言。",
        "。不要保存。",
        "。同伴没同意",
        "。更正一下，改到3月11日",
        "。换城和退房都改到10号",
    ],
)
def test_cannot_crop_withdrawals(suffix: str) -> None:
    assert not matches_delta(BASE + suffix, CHANGE, FIRST, LAST)


@pytest.mark.parametrize(
    "message",
    [
        "如果" + BASE,
        "不要把换城日改成3月10日",
        "把换城日改到2028年3月10日",
        "帮我把3月10日的预约改个时间",
        "3月10日去长崎，改下备注",
        "请把换城从8号改到10号",
        "把最后退房改到3月10日。",
        "把换城改到4月10号",
        "把换城日期推迟到11号",
        "复述一下：" + BASE,
    ],
)
def test_wrong_source_rejected(message: str) -> None:
    assert not matches_delta(message, CHANGE, FIRST, LAST)


def test_delta_requires_exact_old_state_and_never_applies() -> None:
    for field, value in (
        ("previous_day", "2027-03-08"),
        ("previous_day", None),
        ("mode", "apply"),
        ("mode", "keep"),
        ("day", "2028-03-10"),
        ("day", "2027-03-09"),
        ("boundary", "arrival"),
    ):
        assert not matches_delta(BASE, CHANGE.model_copy(update={field: value}), FIRST, LAST)


@pytest.mark.parametrize(
    "sentence",
    [
        "请把换城改到3月10日，先别给我预览。",
        "请把换城改到3月10日，先只算下几晚。",
        "订单别动。我同事写的：请把换城改到3月10日。",
        "请把换城改到3月10日。别动日期和订单",
        "把第二城退房改到3月10日",
        "原定3月8号换城，帮我改到3月10号。",
        "3月9日换城。请把换城那天的复诊改到3月10日。",
        "请把换城从3月9日改到3月10日。我不要出确认卡。",
        "请把餐厅改到3月10日。",
    ],
)
def test_no_card_from_background_or_no_permission(sentence: str) -> None:
    assert not matches_delta(sentence, CHANGE, FIRST, LAST)


@pytest.mark.parametrize(
    "text",
    [
        "我原先想改换城到3月10日，最后决定还是不变了。",
        BASE + "。计划和订单都照旧。",
        BASE + "。保留原有计划和订单。",
        BASE + "。再把返程定在3月16日航班。",
        "换城日原定3月9日，他叫我改到3月10号。",
        BASE + "。计划、订单别动。",
        "若把换城改到3月10日，几晚？订单别动。",
    ],
)
def test_mixed_locks_or_unconfirmed_scope(text: str) -> None:
    assert not matches_delta(text, CHANGE, FIRST, LAST)


@pytest.mark.parametrize(
    ("text", "boundary", "day", "previous"),
    [
        ("帮我把福冈入住改3月8号，其他都不动", "transfer", "2027-03-08", "2027-03-09"),
        (
            "临时改期，3月10日就从福冈退房去长崎，两头不变。",
            "departure",
            "2027-03-10",
            "2027-03-15",
        ),
        ("换城日调整到3月12日，演出是3月10日。", "transfer", "2027-03-10", "2027-03-09"),
        (
            "同学3月10号到长崎，等下见他。计划改下，12号才搬去长崎住。",
            "transfer",
            "2027-03-10",
            "2027-03-09",
        ),
        (
            "我说要不3月10日换城。你别跟着改，计划和订单一概保持原样。",
            "transfer",
            "2027-03-10",
            "2027-03-09",
        ),
    ],
)
def test_day_in_message_is_insufficient_without_matching_trip_action(
    text: str, boundary: str, day: str, previous: str
) -> None:
    args = CHANGE.model_copy(update=dict(boundary=boundary, day=day, previous_day=previous))
    assert not matches_delta(text, args, FIRST, LAST)


@pytest.mark.parametrize(
    "suffix", ["。还有个3月8号。", "，另一个是3月8日", "。3月8号。", "，也可能是8号。"]
)
def test_unassigned_alternative_date_stops_card(suffix: str) -> None:
    assert not matches_delta(BASE + suffix, CHANGE, FIRST, LAST)


@pytest.mark.parametrize(
    "text",
    [
        BASE + "。先不出卡。",
        BASE + "。不需要确认卡。",
        BASE + "。之前那条先取消。",
        "3月10日换城只想知道调整后几晚",
        "我先算一下：换城改到3月10日。",
        "3月10日同事换城。帮我改下行程，3月12号才搬去长崎。",
        BASE + "。我同事说其实原样就好，请取消。",
    ],
)
def test_card_denial_and_other_party_target(text: str) -> None:
    assert not matches_delta(text, CHANGE, FIRST, LAST)


@pytest.mark.parametrize(
    "detail",
    [
        "。最后还是3月15日退房。",
        "。我只想知道调整后两地各几晚。",
        "。3月2日入住，3月15日离开照旧。",
        "。头尾两个日期保持原样。",
        "。开会时间提前到3月8号了。",
    ],
)
def test_preserved_boundaries_and_external_events_are_distinct(detail: str) -> None:
    assert matches_delta(BASE + detail, CHANGE, FIRST, LAST)


def test_recheck_cannot_restore_revoked_or_unverified_change() -> None:
    from backend.tools.stay_recheck import ACTIONS, reconsider

    message = "请把换城日从3月9日改到3月10日，实际预订别动。"
    assert not matches_delta(message, CHANGE, FIRST, LAST)
    assert reconsider(message, CHANGE, FIRST, LAST, ("bookings",))
    assert not reconsider(message, CHANGE, FIRST, LAST, ())
    for field, value in (
        ("day", "2027-03-11"),
        ("mode", "apply"),
        ("mode", "quote"),
        ("previous_day", "2027-03-08"),
        ("evidence", message),
    ):
        assert not reconsider(
            message, CHANGE.model_copy(update={field: value}), FIRST, LAST, ACTIONS
        )
    for suffix in (
        "请取消。",
        "要不还是9日吧。",
        "还是照旧吧。",
        "先别给我出卡。",
        "计划和订单都保持原样。",
        "这事撤回。",
        "换城时间不变。",
        "我先算一下。",
    ):
        assert not reconsider(message + suffix, CHANGE, FIRST, LAST, ACTIONS), suffix


def test_relative_proposal_needs_a_single_anchor_and_exact_difference() -> None:
    from backend.tools.stay_recheck import reconsider

    text = "请把换城日从3月9日推迟到后一天。"
    assert reconsider(text, CHANGE, FIRST, LAST, ("offset",))
    for message in (
        "请把换城日从3月8日推迟到后一天。",
        "请把换城日从3月9日推迟到前一天。",
        "请把换城日从3月9日推迟到后一天或第二天。",
        "请把换城日推迟到第二天。",
    ):
        assert not reconsider(message, CHANGE, FIRST, LAST, ("offset",))


@pytest.mark.parametrize(
    "message",
    [
        "我只想知道把换城改到3月10日两地各住几晚？",
        "请把换城改到3月10日，先只算下两地各几晚。",
        "请把换城日改到3月10日。3月2日、3月9日、3月15日还是按原计划。",
        "请把换城日改到3月10日。3月2日、3月9日、3月15日，这两个日子别动。",
    ],
)
def test_review_cannot_drop_a_lock_on_the_target(message: str) -> None:
    from backend.tools.stay_recheck import ACTIONS, reconsider

    assert not reconsider(message, CHANGE, FIRST, LAST, ACTIONS)


def test_return_to_a_city_is_not_departure_from_that_city() -> None:
    from backend.tools.stay_recheck import ACTIONS, reconsider

    args = CHANGE.model_copy(
        update=dict(boundary="departure", previous_day="2027-03-15", day="2027-03-11")
    )
    assert not reconsider("请把回长崎那天改到3月11日。", args, FIRST, LAST, ACTIONS)


def test_never_erase_deferred_authority_or_conflicting_relative_anchor() -> None:
    from backend.tools.stay_recheck import ACTIONS, reconsider

    assert not reconsider("请把换城改到3月10日。等我开完会再改。", CHANGE, FIRST, LAST, ACTIONS)
    assert not reconsider("3月11日开会，13号演出，换城挪到前一天。", CHANGE, FIRST, LAST, ACTIONS)


@pytest.mark.parametrize(
    "suffix",
    [
        "3月2日、3月15日和所有日期都还是按原计划。",
        "3月2日、3月15日和中间那天还是按原计划。",
        "我和同伴还没好好商量过，等商量好了再改。",
        "我们还没好好讨论，先等等。",
        "我还没确认好，别出卡。",
    ],
)
def test_recheck_never_discards_undecided_authority_or_extra_locks(suffix: str) -> None:
    from backend.tools.skill_config import REVIEWED_RECHECK
    from backend.tools.stay_recheck import reconsider

    assert not reconsider("请把换城日改到3月10日。" + suffix, CHANGE, FIRST, LAST, REVIEWED_RECHECK)
