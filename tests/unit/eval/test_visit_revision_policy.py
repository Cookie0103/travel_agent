"""已授权补丁的空写只能变成一次明确登记，不能扩大其他权限。"""

from dataclasses import replace
from datetime import timedelta

import pytest

from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)
from backend.domain.visit_policy import VisitProgram
from eval.evolve.visit_replay import DAY, INITIAL, OMITTED, ROOM, Prefix
from eval.evolve.visit_revision import expanded, propose, trial

PROGRAM = VisitProgram(
    rules=(("deferred", "stop"), ("named", "register"), ("pace", "isolate")), rank=True
)
ACTIONS = frozenset(("register", "isolate"))
KNOWN = INITIAL.model_copy(update={"adults": 2})
VISIT = "必去：清水寺"


@pytest.mark.parametrize(
    "text",
    ["两名成人，清水寺必去。", "必去：清水寺。", "清水寺必须去。", "清水寺必去，不想走太多路。"],
)
def test_one_real_change_one_revision(text: str) -> None:
    current = KNOWN.model_copy(update={"revision": 7})
    actor = OMITTED.model_copy(update={"expected_revision": 7})
    proposed = propose(actor, text, current, PROGRAM, ACTIONS)
    after, changed = apply_request_patch(current, proposed, DAY)
    assert changed == {"hard_constraints"} and after.revision == 8
    assert after.hard_constraints == (*ROOM, VISIT)
    assert proposed.explicit_fields == ("hard_constraints",)
    assert propose(actor, text, after, PROGRAM, ACTIONS) == actor
    repeated = actor.model_copy(update={"expected_revision": 8})
    assert propose(repeated, text, after, PROGRAM, ACTIONS) == repeated


@pytest.mark.parametrize(
    "text",
    [
        "他想去京都，清水寺必去。",
        "我同事的要求是清水寺必去。",
        "清水寺必去，暂时不要保存。",
        "三名成人，清水寺必去。",
        "清水寺必去，别排了。",
        "如果有空，清水寺必去。",
        "清水寺必去，改成金阁寺。",
        "先不去清水寺必去。",
        "清水寺必去，不能写入。",
        "现在只作参考，清水寺必去。",
        "二条城必去，清水寺必去。",
        "‘清水寺必去’。",
        "明天去不了，清水寺必去。",
        "你说清水寺必去。",
        "清水寺必去，给另一个人安排。",
        "清水寺必去，禁止记录。",
        "清水寺必去，只有晴天去。",
        "清水寺必去，暂缓。",
        "清水寺必去吗？",
        "禁止登记清水寺必去。",
        "暂定清水寺必去。",
        "假定清水寺必去。",
        "三个人清水寺必去。",
        "京都，东京，清水寺必去。",
        "清水寺、金阁寺必去。",
        "不想太赶，禁止登记清水寺必去。",
    ],
)
def test_do_not_assign_someone_elses_plans_or_revoked_visits(text: str) -> None:
    assert propose(OMITTED, text, KNOWN, PROGRAM, ACTIONS) == OMITTED


def test_do_not_expand_unrelated_updates_or_parent_veto() -> None:
    text = "清水寺必去。"
    for values in (
        {"set": {"adults": 3}},
        {"set": {"rooms": 1}},
        {"clear": ["child_ages"]},
        {"set": {"adults": 2, "rooms": 1}},
        {"set": {"adults": 2}, "explicit_fields": ["adults"]},
    ):
        patch = ConversationRequestPatch.model_validate({"expected_revision": 0, **values})
        assert propose(patch, text, KNOWN, PROGRAM, ACTIONS) == patch
    assert propose(OMITTED, text, INITIAL, PROGRAM, ACTIONS) == OMITTED
    assert propose(OMITTED, text, KNOWN, VisitProgram(), ACTIONS) == OMITTED
    other = TravelRequest(city="大阪", adults=2, start_date=DAY + timedelta(days=1))
    assert propose(OMITTED, "京都，清水寺必去。", other, PROGRAM, ACTIONS) == OMITTED


def test_only_observed_actions_can_be_kept_and_losses_override_gains() -> None:
    example = Prefix("s", "omission", "清水寺必去。", INITIAL, OMITTED, (*ROOM, VISIT), ("清水寺",))
    original, duplicate = expanded((example,))
    assert original == example and duplicate == replace(example, current=KNOWN)
    assert trial(PROGRAM, (original,))[0] == frozenset()
    selected, history = trial(PROGRAM, (original, duplicate))
    assert selected == {"register"} and history[-1]["gained"] == [1]
    contradictory = replace(duplicate, expected=ROOM, targets=())
    selected, history = trial(PROGRAM, (duplicate, duplicate, contradictory))
    assert not selected and history[0]["lost"] == [2]
    assert not history[0]["kept"]
