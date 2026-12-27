"""同一条受信更新在遗漏、正确值与撤回场景下的实际请求状态。"""

from datetime import date

import pytest

from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)
from eval.evolve.repair_policy import FIXED, repair
from eval.evolve.visit_replay import DAY, INITIAL, OMITTED, ROOM


@pytest.mark.parametrize("dates", ["12月8日到10日", "12/8入住两晚", "12月8号起三天两晚"])
def test_one_patch_restores_only_grounded_omissions(dates: str) -> None:
    text = f"福冈，{dates}，没有孩子。大濠公园必去。"
    trial = repair(FIXED, text, INITIAL, OMITTED, today=DAY, authorized=True)
    state, changed = apply_request_patch(INITIAL, trial, DAY)
    assert state.start_date == date(2026, 12, 8)
    assert state.end_date == date(2026, 12, 10)
    assert state.child_ages == ()
    assert state.adults == 2 and state.revision == 1
    assert state.hard_constraints == (*ROOM, "必去：大濠公园")
    assert changed == {"adults", "start_date", "end_date", "child_ages", "hard_constraints"}


@pytest.mark.parametrize(
    "text",
    [
        "12月8日到10日或12月15日到17日去福冈。",
        "不去福冈了，放弃12月8日到10日。",
        "12月8日到10日，先不登记。",
        "如果12月8日到10日去福冈，酒店有空吗？",
        "12月8日到10日去福冈，三晚。",
        "他说12月8日到10日去福冈。",
        "12月8日退房，住两晚。",
        "12月8日去福冈，12月9日去大阪，各住两晚。",
        "12月8日到10日博物馆闭馆。",
        "京都12月8日起住两晚，之后去大阪住三晚。",
        "12月8日到10日去福冈，时间还没定。",
        "12月8日到10日先别记，另外一组12月12号到14号。",
        "12月32号起两晚。",
        "12月8号到10号，明天再决定。",
        "别人的计划是12月8日到10日去京都。",
        "他想12月8日到10日去福冈。",
        "12月8日到10日是京都活动日期。",
        "福冈，12月8日到10日有展览，行程另定。",
        "我下周想去京都：12月14日到16日。",
        "12月8日到10日朋友在京都，我想提前去看看。",
        "博物馆特展12月8日到10日。",
        "展览时间：12月8日到10日。",
        "去京都，电影节，12月8日到10日。",
        "我在核对他12月8日到10日的入住时间。",
        "朋友去东京，日期是12月8日到10日。",
        "日期为12月8日到10日，这只是别人的计划。",
        "京都12月8日到10日，别记录。",
        "福冈，12月8日到10日，具体还没确定。",
        "12月8日到10日取消，等我确认。",
        "小李去东京，12月8日到10日。",
    ],
)
def test_unsupported_or_conditional_dates_are_not_written(text: str) -> None:
    assert repair(FIXED, text, INITIAL, OMITTED, today=DAY, authorized=True) == OMITTED


def test_off_phase_protected_or_conflicting_patch_is_unchanged() -> None:
    text = "京都12月8号到10号。"
    assert repair(FIXED, text, INITIAL, OMITTED, today=DAY) == OMITTED
    for current, patch in (
        (TravelRequest(revision=1), OMITTED),
        (TravelRequest(start_date=date(2026, 12, 6)), OMITTED),
        (INITIAL, OMITTED.model_copy(update={"clear": ("end_date",)})),
        (
            INITIAL,
            ConversationRequestPatch.model_validate(
                {"expected_revision": 0, "set": {"start_date": "2026-12-09"}}
            ),
        ),
    ):
        assert repair(FIXED, text, current, patch, today=DAY, authorized=True) == patch
    assert (
        repair(
            FIXED,
            text,
            INITIAL,
            OMITTED,
            today=DAY,
            authorized=True,
            protected=frozenset({"end_date"}),
        )
        == OMITTED
    )


def test_completes_agreeing_partial_range_without_overriding_original() -> None:
    patch = ConversationRequestPatch.model_validate(
        {"expected_revision": 0, "set": {"start_date": "2026-12-08", "rooms": 1}}
    )
    text = "京都12月8日到12月10日。"
    trial = repair(FIXED, text, INITIAL, patch, today=DAY, authorized=True)
    assert trial.set_fields.end_date == date(2026, 12, 10)
    assert trial.set_fields.start_date == patch.set_fields.start_date
    assert trial.set_fields.rooms == 1
    assert repair(FIXED, text, INITIAL, trial, today=DAY, authorized=True) == trial


def test_selection_cannot_turn_ignored_wrong_fields_into_a_win() -> None:
    from eval.evolve.repair_replay import Example, Facts, compare, fit

    rows = (
        Example("a", "first", "京都12月8号到10号，没有孩子。", Facts(None, None, (), ())),
        Example("a", "second", "去大阪12/11到13，没小孩。", Facts(None, None, (), ())),
        Example(
            "b",
            "third",
            "京都，12/15入住两晚。",
            Facts(date(2026, 12, 15), date(2026, 12, 17), None, ()),
        ),
        Example("c", "other", "天气怎么样？", Facts()),
    )
    selected, _ = fit(rows)
    report = compare(rows, selected)
    assert report["gained_sources"] == ["a"]
    assert report["lost_sources"] == []
    assert report["arms"]["learned"]["passed"] == 3
    assert report["arms"]["fixed"]["wrong_ids"] == ["first", "second"]
    assert report["arms"]["fixed"]["background_errors"] == 0
    assert report["tasks"] == 4 and report["sources"] == 3


def test_cannot_learn_by_peeking_at_later_turns_or_task_names() -> None:
    from eval.evolve.repair_replay import Example, Facts, compare, fit

    rows = (
        Example("s1", "one", "京都12月8日到10日。", Facts(date(2026, 12, 8), date(2026, 12, 10))),
        Example("s1", "one", "稍后再说", Facts()),
        Example("s2", "two", "京都12月8日到10日。", Facts()),
    )
    policy, _ = fit(rows)
    out = compare(rows, policy)
    assert out["arms"]["fixed"]["outcomes"] == {"one": True}
    assert out["arms"]["fixed"]["background_errors"] == 1
    assert policy == FIXED


def test_exact_same_full_task_does_not_count_a_second_time() -> None:
    from eval.evolve.repair_replay import Example, Facts, compare

    row = Example("s1", "a", "没有孩子。", Facts(ages=()))
    trial = compare((row, row), FIXED)
    assert trial["targets"] == trial["arms"]["fixed"]["passed"] == 1
    assert not trial["gained_sources"] and not trial["lost_sources"]


@pytest.mark.parametrize(
    "text",
    [
        "先帮我比较大阪12月8日入住两晚的酒店。",
        "12月8日到10日带7岁的孩子去大阪。",
        "一个人去大阪，12月8号起住两晚。",
    ],
)
def test_clearly_stated_stay_is_an_action_in_the_strong_control(text: str) -> None:
    trial = repair(FIXED, text, INITIAL, OMITTED, today=DAY, authorized=True)
    assert (trial.set_fields.start_date, trial.set_fields.end_date) == (
        date(2026, 12, 8),
        date(2026, 12, 10),
    )


@pytest.mark.parametrize(
    "text",
    [
        "福冈@，活动安排12月8日至10日。",
        "福冈@，参赛时间12月8日至10日。",
        "别人要查酒店，12月8日到10日去京都。",
        "大阪12月8日到10日，记在朋友的行程里。",
        "不必写入，京都12月8号到10号。",
        "京都12月8日到10日，只是备忘，不保存。",
        "福冈12月8日至10日，不要记；没有孩子。",
    ],
)
def test_no_write_for_a_different_trip_or_without_user_consent(text: str) -> None:
    assert repair(FIXED, text, INITIAL, OMITTED, today=DAY, authorized=True) == OMITTED


def test_ceiling_allows_switching_every_turn_but_does_not_rescore_a_frozen_policy() -> None:
    from eval.evolve.repair_replay import Example, Facts, compare

    rows = (
        Example("s1", "task", "京都12月8日到10日。", Facts(date(2026, 12, 8), date(2026, 12, 10))),
        Example("s1", "task", "大阪12月11日到13日，没有孩子。", Facts(ages=())),
        Example("s2", "not_supported", "还在考虑。", Facts(ages=(8,))),
    )
    split = compare(rows, FIXED)
    assert split["ceiling"]["extra_tasks"] == ["task"]
    assert split["ceiling"]["extra_sources"] == ["s1"]
    assert split["ceiling"]["unreachable"] == ["not_supported"]
    assert split["arms"]["fixed"]["passed"] == split["arms"]["learned"]["passed"] == 0


def test_task_cannot_straddle_two_sources() -> None:
    from eval.evolve.repair_replay import Example, Facts, compare

    with pytest.raises(ValueError):
        compare(
            (Example("s1", "a", "没有孩子。", Facts(ages=())), Example("s2", "a", "京都", Facts())),
            FIXED,
        )


def test_mismatching_destination_does_not_mix_two_requests() -> None:
    current = TravelRequest(city="京都")
    text = "大阪12月8号到10号，没有小孩。"
    assert repair(FIXED, text, current, OMITTED, today=DAY, authorized=True) == OMITTED


def test_already_correct_request_keeps_all_user_confirmed_values() -> None:
    current = TravelRequest(
        city="京都",
        start_date=date(2026, 12, 8),
        end_date=date(2026, 12, 10),
        child_ages=(),
        hard_constraints=("必去：清水寺", *ROOM),
    )
    text = "京都12月8号到10号，没有小孩。清水寺必去。"
    assert repair(FIXED, text, current, OMITTED, today=DAY, authorized=True) == OMITTED
    assert repair(FIXED, text, current, OMITTED, today=DAY, authorized=False) == OMITTED


@pytest.mark.parametrize(
    "text",
    [
        "京都，12月8日到10日，没有孩子。请勿记录。",
        "京都，12月8日到10日，没有孩子。禁止录入。",
        "福冈，12月8日入住，航程两天。",
        "京都，12月8日出发，培训两天。",
        "京都，12月8日入住，游船两晚。",
    ],
)
def test_declining_storage_or_unrelated_duration_keeps_the_actor_patch(text: str) -> None:
    assert repair(FIXED, text, INITIAL, OMITTED, today=DAY, authorized=True) == OMITTED


@pytest.mark.parametrize("text", ["12月8日福冈，两晚。", "福冈两晚酒店帮我看看，12月8日入住。"])
def test_standalone_stay_length_can_complete_an_explicit_check_in(text: str) -> None:
    trial = repair(FIXED, text, INITIAL, OMITTED, today=DAY, authorized=True)
    assert trial.set_fields.end_date == date(2026, 12, 10)
