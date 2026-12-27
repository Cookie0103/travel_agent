from dataclasses import replace
from datetime import date

import pytest

from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)
from eval.evolve.visit_context import Frozen, diagnose, fit, propose, trial
from eval.evolve.visit_replay import DAY, OMITTED, ROOM, Prefix

STATE = TravelRequest(
    city="京都",
    adults=2,
    start_date=date(2026, 12, 4),
    end_date=date(2026, 12, 6),
    child_ages=(8,),
    rooms=1,
    hard_constraints=ROOM,
)
TEXT = "京都12月4号起两晚，两个大人带一个8岁孩子，一间房，坐公共交通，清水寺必去。"
VISIT = "必去：清水寺"


@pytest.fixture(scope="module")
def policy() -> Frozen:
    return fit()


def test_bind_to_one_trip_and_preserve_all_other_fields(policy: Frozen) -> None:
    patch = propose(OMITTED, TEXT, STATE, policy)
    assert diagnose(OMITTED, TEXT, STATE, policy) == "register"
    saved, changed = apply_request_patch(STATE, patch, DAY)
    assert changed == {"hard_constraints"}
    assert saved.hard_constraints == (*ROOM, VISIT)
    assert saved.revision == STATE.revision + 1
    assert patch.explicit_fields == ("hard_constraints",)
    assert propose(OMITTED, TEXT, saved, policy) == OMITTED
    assert propose(OMITTED, TEXT, STATE, replace(policy, contexts=frozenset())) == OMITTED


@pytest.mark.parametrize(
    "text",
    [
        TEXT.replace("两晚", "三晚"),
        TEXT.replace("12月4", "11月4"),
        TEXT.replace("8岁", "7岁"),
        TEXT.replace("两个大人", "三个大人"),
        TEXT.replace("一间房", "两间房"),
        TEXT.replace("京都", "大阪"),
        TEXT.replace("清水寺", "大阪城"),
        TEXT.replace("清水寺", "不存在的寺"),
        TEXT.replace("12月4号", "12月45号"),
        TEXT.replace("12月4号", "12月4号，12月4号"),
        TEXT.replace("坐公共交通", "1个大人"),
        TEXT.replace("8岁", "18岁"),
        TEXT + "朋友的安排。",
        "如果天气好，" + TEXT,
        TEXT + "先不登记。",
        "别人的行程，" + TEXT,
        TEXT + "换成金阁寺。",
        TEXT + "别去。",
        "他说，" + TEXT,
        TEXT + "除非晴天。",
        TEXT + "大阪城必去。",
        TEXT + "暂缓。",
        TEXT + "另一天再说。",
        "二条城必去，12月5日有展览。",
        "京都12月4日，只有天晴，清水寺必去。",
        "奈良、京都，清水寺必去。",
        "京都12月4日，去东京，清水寺必去。",
    ],
)
def test_conflict_unknown_or_withdrawal_does_not_change_actor(policy: Frozen, text: str) -> None:
    assert propose(OMITTED, text, STATE, policy) == OMITTED


def test_refuse_unrelated_or_stale_changes(policy: Frozen) -> None:
    for payload in (
        {"set": {"adults": 3}},
        {"set": {"adults": 2, "rooms": 1}},
        {"set": {"adults": 2}, "explicit_fields": ["adults"]},
        {"clear": ["rooms"]},
    ):
        actor = ConversationRequestPatch.model_validate({"expected_revision": 0, **payload})
        assert propose(actor, TEXT, STATE, policy) == actor
    for state in (
        STATE.model_copy(update={"revision": 1}),
        STATE.model_copy(update={"hard_constraints": ("第二天留空",)}),
        STATE.model_copy(update={"soft_constraints": ("先别安排",)}),
    ):
        assert propose(OMITTED, TEXT, state, policy) == OMITTED


def test_fallback_is_an_independent_request_not_a_conditional_visit(policy: Frozen) -> None:
    extra = TEXT + "下雨请给个室内备选。"
    assert propose(OMITTED, extra, STATE, policy).set_fields.hard_constraints == (*ROOM, VISIT)
    for text in (
        "下雨请给个室内备选。" + TEXT,
        "下雨的话，" + TEXT,
        TEXT + "清水寺仅作备选。",
        TEXT + "下雨的话改成备选。",
        TEXT + "下雨请给备选，原计划作废。",
    ):
        assert propose(OMITTED, text, STATE, policy) == OMITTED


def test_day_trip_needs_one_city_consistent_times_and_no_unknown_text(policy: Frozen) -> None:
    trip = (
        "12月4日就我一个成人，9点到达京都站，18点离开京都站，"
        "清水寺必去。坐公交往返，帮我安排当天行程。"
    )
    current = TravelRequest(adults=1)
    actor = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": 1}})
    assert propose(actor, trip, current, policy).set_fields.hard_constraints == (VISIT,)
    for text in (
        trip.replace("18点", "8点"),
        trip.replace("京都站", "东京站"),
        trip + "算了。",
        trip.replace("12月4日", "@"),
        trip + "20点离开京都站。",
        trip + "他们的行程。",
    ):
        assert propose(actor, text, current, policy) == actor


def test_only_failures_propose_and_a_single_regression_vetoes(policy: Frozen) -> None:
    parent = replace(policy, contexts=frozenset())
    x = Prefix("a", "omission", TEXT, STATE, OMITTED, (*ROOM, VISIT), ("清水寺",))
    other = replace(x, source="b")
    veto = replace(x, source="c", expected=ROOM, targets=())
    assert trial(parent, (veto,)) == (parent, [])
    selected, log = trial(parent, (x, x, other))
    assert selected.contexts and len(log) == 1
    assert log[0]["gained"] == [0, 1, 2] and log[0]["gained_sources"] == ["a", "b"]
    blocked, log = trial(parent, (x, other, veto))
    assert blocked == parent and log[0]["lost"] == [2]
    assert not log[0]["kept"]
