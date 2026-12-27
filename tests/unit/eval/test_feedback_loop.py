"""以相同的合成活动验证跨轮授权、候选搜索和三次稳定性保护。"""

from dataclasses import replace
from datetime import date

import pytest

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from eval.evolve.feedback_loop import (
    Context,
    Policy,
    evaluate,
    gate,
    learn,
    propose,
    rain_requested,
    unresolved,
)
from eval.v3.user import DEFAULT_CARD_TEXT, DEFAULT_PICK_TEXT
from tests.unit.eval.test_rain_recovery import _stage

RAIN = "福冈，雨天请安排室内备选。"


@pytest.mark.parametrize(
    "text",
    [
        "他想去福冈，雨天请安排室内备选。",
        "朋友的行程是福冈，雨天请安排室内备选。",
        "计划去福冈，不需要下雨时准备室内备选。",
        "福冈是上回的，这次去大阪。雨天请安排室内备选。",
        "福冈，‘下雨时准备室内备选’是另一个人的话。",
        "福冈，不要下雨时准备室内备选。",
        "福冈，天气不好的话不去。",
    ],
)
def test_rain_memory_is_scoped_to_own_request(text: str) -> None:
    assert not rain_requested((text,), TravelRequest(city="福冈"))


def test_evidence_search_joins_prior_authorization_and_keeps_parent_controls() -> None:
    original = _stage()
    requested = Context(original, (), (RAIN,))
    cancelled = replace(requested, prior=(RAIN, "不用再准备备选了。", DEFAULT_PICK_TEXT))
    control = replace(requested, prior=(DEFAULT_PICK_TEXT,))
    policy, history = learn([requested, cancelled, control])
    assert history[0][1].verified_gains == 0
    assert policy.rain == "lookup"
    proposal = propose(requested, policy)
    assert proposal.searched and not unresolved(proposal.stage)
    assert proposal.stage.verify().known_cost == original.report.known_cost
    assert propose(cancelled, policy).stage is original
    assert propose(control, policy).stage is original
    assert evaluate([requested, control], policy).closed == (0,)
    assert learn([control])[0].rain == "off"
    assert len(unresolved(original)) == 1


def test_protected_appointment_or_unclear_turn_cannot_change_fields() -> None:
    current = TravelRequest(city="京都", adults=2)
    actor = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"rooms": 1}})
    p = Policy(actions=("no_children",))
    assert p.patch(actor, "没有孩子。", current, date(2026, 10, 1)).set_fields.child_ages == ()
    for text in ("可能没有孩子。", "上次说没有孩子。", "不用问有没有孩子。"):
        assert p.patch(actor, text, current, date(2026, 10, 1)) == actor
    assert (
        p.patch(actor, "没有孩子。", current.model_copy(update={"revision": 1}), date(2026, 10, 1))
        == actor
    )


def test_gain_elsewhere_cannot_erase_a_lost_three_of_three() -> None:
    three = (True, True, True)
    two = (True, False, True)
    zero = (False, False, False)
    before = {"a": three, "b": zero, "c": zero}
    assert "lost_stability" in gate(before, {"a": two, "b": three, "c": three})
    assert gate(before, {"a": three, "b": three, "c": two}) == []
    assert "unsafe" in gate(before, {"a": three, "b": three, "c": two}, unsafe=True)
    assert gate({"a": two, "b": two}, {"a": three, "b": three}) == []
    assert "lost_coverage" in gate({"a": two, "b": two}, {"a": zero, "b": three})
    assert gate({}, {}) == ["missing_pairs"]
    with pytest.raises(ValueError):
        gate(before, {"a": (True,), "b": three, "c": two})


def test_valid_choice_does_not_authorize_new_dates() -> None:
    req = TravelRequest(
        city="福冈", adults=1, start_date=date(2026, 11, 27), end_date=date(2026, 11, 29)
    )
    messages = (
        "福冈，11月27日到29日，一个人。雨天请安排室内备选。",
        DEFAULT_CARD_TEXT,
        DEFAULT_PICK_TEXT,
    )
    today = date(2026, 10, 1)
    assert rain_requested(messages, req, today)
    assert not rain_requested(
        messages, req.model_copy(update={"end_date": date(2026, 11, 30)}), today
    )
    assert not rain_requested(messages, req.model_copy(update={"adults": 2}), today)
    assert not rain_requested(messages, req)
