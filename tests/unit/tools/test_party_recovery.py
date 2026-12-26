"""只有本轮可核验、明确、未填的同行信息才能被候选补进同一个请求。"""

from datetime import date

import pytest

from backend.domain.choices import trip_ask_form
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.services.choices import trip_ask_prompt
from backend.tools.grounding import grounded_fields


def patch(**values: object) -> ConversationRequestPatch:
    return ConversationRequestPatch.model_validate({"expected_revision": 0, "set": values})


@pytest.mark.parametrize(
    "text",
    [
        "两个成人带一个六岁小孩，一间。",
        "我和两个大人，不确定要不要带孩子。",
        "导游说，没小孩。",
        "如果没有儿童，多少钱？",
        "大人有两个。",
        "只有成人票，另有一位孩子。",
    ],
)
def test_adult_count_cannot_erase_a_confirmed_child(text: str) -> None:
    assert not grounded_fields(
        patch(child_ages=[]),
        ("child_ages",),
        text,
        TravelRequest(child_ages=(6,)),
        today=date(2026, 1, 1),
    )


def test_party_prompt_does_not_send_an_incomplete_booking_to_search() -> None:
    form = trip_ask_form(TravelRequest(), ("hotel_comparison",))
    assert form
    result = trip_ask_prompt(form, {})
    assert "儿童" in result and "先逐住宿段搜索酒店" not in result
    assert "没有儿童" in trip_ask_prompt(form, {"children": ("none",)})


@pytest.mark.parametrize(
    "text",
    [
        "没有儿童票。",
        "朋友说，没小孩。",
        "这次没小孩，另外带一个宝宝。",
        "不带娃，带着6岁的孩子。",
        "假如没孩子？",
        "都是成人，另有一位小学生。",
        "如果带孩子6岁，价格怎么算？",
        "带着6岁的孩子，可能还带一个。",
        "我俩成人一间。",
        "两个成人，带一个6岁孩子和一个4岁孩子。",
        "上次带孩子6岁。",
        "带8岁孩子，孩子不来。",
        "带18岁的孩子。",
        "听同学说，没儿童。",
    ],
)
def test_ambiguous_text_preserves_the_actor(text: str) -> None:
    from backend.tools.party_recovery import recover_party

    original = patch(adults=2)
    assert recover_party(
        original, text, TravelRequest(), ("no_children", "age_in_trip"), today=date.today()
    ) == (original, None)


def test_duel_runs_before_write_and_respects_actor_and_revision() -> None:
    from backend.tools.party_recovery import recover_party

    def attempt(
        original: ConversationRequestPatch, request: TravelRequest
    ) -> ConversationRequestPatch:
        return recover_party(
            original, "大阪两晚，带着6岁的孩子。", request, ("age_in_trip",), today=date.today()
        )[0]

    base = TravelRequest()
    original = patch(adults=2)
    selected = attempt(original, base)
    assert selected.set_fields.child_ages == (6,)
    assert selected.explicit_fields == original.explicit_fields
    assert base.child_ages is original.set_fields.child_ages is None
    for state in (
        TravelRequest(revision=1),
        TravelRequest(adults=2),
        TravelRequest(child_ages=()),
        TravelRequest(child_ages=(4,)),
    ):
        assert attempt(original, state) is original
    for p in (
        patch(adults=2, child_ages=[]),
        patch(rooms=4, adults=1),
        ConversationRequestPatch(expected_revision=0, clear=("child_ages",)),
    ):
        assert attempt(p, base) is p


def test_party_program_is_eval_only_and_frozen() -> None:
    from backend.tools.skill_config import SkillConfig
    from eval.evolve.party import examples, learn, measure, search, select
    from scripts.live.edit_program import candidate

    suite = examples()
    ranking = search(suite)
    assert len(ranking) == 16
    assert select(ranking).fixed == 14
    assert select(ranking).stage == "on_update"
    actions = learn()
    assert actions == ("no_children", "age_in_trip")
    assert measure(actions, examples("validation"), "on_update").wrong == 0
    config = SkillConfig(edit_recovery=candidate(), party_actions=actions)
    dsn = "postgresql://localhost/travel_agent_eval_" + "0" * 32
    config.authorize(evaluation=True, dsn=dsn)
    with pytest.raises(ValueError):
        config.authorize(evaluation=False, dsn=dsn)
    with pytest.raises(ValueError):
        config.authorize(evaluation=True, dsn="postgresql://localhost/business")
    with pytest.raises(ValueError):
        SkillConfig(edit_recovery=candidate(), party_actions=("age_reply",)).authorize(
            evaluation=True, dsn=dsn
        )
    with pytest.raises(ValueError):
        SkillConfig(party_actions=actions).authorize(evaluation=True, dsn=dsn)


@pytest.mark.parametrize(
    "statement", ["都是成人没有小孩，住两间。", "我们全是成年人没带孩子。", "只有大人没有儿童。"]
)
def test_repeated_negative_does_not_strip_a_correct_empty_list(statement: str) -> None:
    from backend.tools.party_recovery import guard_empty_party, omitted_party

    correct = patch(adults=2, child_ages=[])
    assert guard_empty_party(correct, statement, TravelRequest()) is correct
    assert omitted_party(statement, ("no_children",)) == ("no_children", ())
    assert (
        guard_empty_party(
            correct, statement, TravelRequest(), partial_group=True
        ).set_fields.child_ages
        is None
    )


@pytest.mark.parametrize(
    "statement",
    [
        "都是成人没有小孩票。",
        "都是成人，另外带一个7岁小孩。",
        "我俩都是成人没有小孩，第三个人是孩子。",
        "同事都是成人没有小孩。",
        "假如都是成人没有儿童。",
    ],
)
def test_repeated_negative_does_not_override_conflicting_party_evidence(statement: str) -> None:
    from backend.tools.party_recovery import explicit_none

    assert not explicit_none(statement)


@pytest.mark.parametrize(
    "text",
    [
        "第一间房，都是成人没有小孩，第二间另外安排。",
        "我这边，都是成人没有小孩。",
        "其中一组，都是成人没有小孩。",
    ],
)
def test_partial_room_cannot_drop_a_known_child(text: str) -> None:
    from backend.tools.party_clause import partial_group
    from backend.tools.party_recovery import guard_empty_party, omitted_party

    current = TravelRequest(adults=2, child_ages=(6,))
    actor = patch(child_ages=[])
    guarded = guard_empty_party(
        actor, text, current, partial_group=partial_group(text, current, actor)
    )
    assert guarded.set_fields.child_ages is None
    assert omitted_party(text, ("no_children",)) is None


@pytest.mark.parametrize(
    ("text", "clear"),
    [
        ("我们两个都是成人没有小孩。", False),
        ("这间房，都是成人没有小孩。", False),
        ("同事，都是成人没有小孩。", False),
        ("这次我们三个人都是成人没有小孩。", True),
        ("这次不带孩子。", True),
        ("这次我们两个人，都是成人。", False),
    ],
)
def test_known_children_require_whole_party_evidence(text: str, clear: bool) -> None:
    from backend.tools.party_clause import partial_group
    from backend.tools.party_recovery import guard_empty_party

    current = TravelRequest(adults=3, child_ages=(6,))
    actor = patch(child_ages=[], rooms=2)
    guarded = guard_empty_party(
        actor, text, current, partial_group=partial_group(text, current, actor)
    )
    assert guarded.set_fields.child_ages == (() if clear else None)
    assert guarded.set_fields.rooms == 2
