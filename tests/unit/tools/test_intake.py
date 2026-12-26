from datetime import date

import pytest

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.intake import Intake, recover

DAY = date(2026, 10, 24)
TEXT = "去京都，12月1号到3号，两个人一间房，没有小孩。"
POLICY = Intake(whole=True, child=True, stay=True, rooms=True)


def proposal(**fields: object) -> ConversationRequestPatch:
    return ConversationRequestPatch.model_validate({"expected_revision": 0, "set": fields})


def test_intake_trials_noops_and_complete_bundle() -> None:
    patch = proposal(city="京都", adults=2)
    joint, added = recover(patch, TEXT, TravelRequest(), DAY, POLICY)
    assert set(added) == {"start_date", "end_date", "rooms", "child_ages"}
    assert joint.set_fields.start_date == date(2026, 12, 1)
    assert joint.set_fields.end_date == date(2026, 12, 3)
    assert joint.set_fields.child_ages == () and joint.set_fields.rooms == 1
    assert joint.explicit_fields == patch.explicit_fields
    assert recover(joint, TEXT, TravelRequest(), DAY, POLICY) == (joint, ())
    assert recover(patch, TEXT, TravelRequest(), DAY, Intake()) == (patch, ())
    assert recover(patch, TEXT, TravelRequest(revision=1), DAY, POLICY) == (patch, ())


@pytest.mark.parametrize(
    "extra",
    [
        "假如",
        "朋友说",
        "不是",
        "上次",
        "之前",
        "不要改",
        "我同事，",
        "这间房，",
        "另一个家庭",
        "第一组，",
        "12月5日或",
        "下周",
        "可能",
        "只查天气，",
        "只举例，",
        "先别写，",
        "机票取消，",
    ],
)
def test_untrusted_or_mixed_context_never_promotes_even_clear_subclauses(extra: str) -> None:
    patch = proposal(city="京都", adults=2)
    assert recover(patch, extra + TEXT, TravelRequest(), DAY, POLICY) == (patch, ())


def test_partial_boundaries_conflicts_and_user_changes() -> None:
    a = proposal(city="京都", adults=2, start_date="2026-12-01")
    assert recover(a, TEXT, TravelRequest(), DAY, POLICY)[0].set_fields.end_date == date(
        2026, 12, 3
    )
    bad = proposal(city="京都", adults=2, start_date="2026-12-02")
    assert recover(bad, TEXT, TravelRequest(), DAY, POLICY) == (bad, ())
    original = TravelRequest(
        city="京都",
        adults=2,
        rooms=2,
        child_ages=(6,),
        start_date=date(2026, 11, 5),
        end_date=date(2026, 11, 8),
    )
    change = proposal(adults=3)
    assert recover(change, TEXT, original, DAY, POLICY) == (change, ())
    assert recover(change, "成人数改成三位。", original, DAY, POLICY) == (change, ())


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize(
    ("scope", "group", "ok"),
    [
        ("五天", "两个人一间房，没有小孩", False),
        ("三日游", "两个人一间房，没有小孩", True),
        ("两晚", "两个人一间房，带一个6岁的孩子", False),
        ("两晚", "两名成人一间房，带一个6岁的孩子", True),
        ("两晚", "两名成人一间房，带两个6岁的孩子", False),
        ("三晚", "两名成人一间房，带一个6岁的孩子", False),
    ],
)
def test_ambiguous_headcount_or_duration_abstains(
    whole: bool, scope: str, group: str, ok: bool
) -> None:
    actor = proposal(city="京都", adults=2)
    text = f"去京都{scope}，12月1号到3号，{group}。"
    _, added = recover(
        actor, text, TravelRequest(), DAY, POLICY.model_copy(update={"whole": whole})
    )
    assert bool(added) is ok


@pytest.mark.parametrize(
    "text",
    [
        "去京都，12月1到3 12间房，没小孩。",
        "去京都，12月1到2　12个人一间房，没小孩。",
        "去京都，12月1到312个人一间房，没小孩。",
        "去京都，12月1号到3号，一间房，带一个6岁的孩子。",
    ],
)
def test_no_merge_or_unsupported_adults(text: str) -> None:
    actor = proposal(city="京都", adults=2)
    assert recover(actor, text, TravelRequest(), DAY, POLICY) == (actor, ())


def test_abstains_when_model_is_replacing_existing_core_fact() -> None:
    actor = proposal(city="京都", adults=2)
    assert recover(actor, TEXT, TravelRequest(city="大阪"), DAY, POLICY) == (actor, ())
