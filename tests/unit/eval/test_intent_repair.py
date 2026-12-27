"""独立的合成输入，不借用历史原始补丁。"""

from datetime import date
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from eval.evolve.intent_repair import Previous, propose

NOW = date(2026, 11, 1)
RUN = RunContext(uuid4())
PARTY = TravelRequest(city="东京", adults=2, child_ages=(8,), transport="taxi", revision=4)
UPDATE = "改成四位成人和一名8岁儿童，全程步行。"
DAY = TravelRequest(city="大阪", revision=2)
SCHEDULE = "11月23日，地铁、慢节奏。请排好行程。"
OLD = RunContext(RUN.user_id, RUN.session_id)
PRIOR = Previous(OLD, RUN, 2, "我们去大阪玩一天。")


def patch(revision: int, **data: object) -> ConversationRequestPatch:
    return ConversationRequestPatch.model_validate(dict(expected_revision=revision, set=data))


def test_only_explicit_whole_party_correction_and_verified_receipt() -> None:
    for actor in (patch(4, adults=4, transport="walk"), patch(4, child_ages=[8])):
        result = propose(RUN, PARTY, actor, UPDATE, today=NOW)
        assert result is not None
        assert set(result.patch.explicit_fields) == {"adults", "transport"}
        assert result.patch.set_fields.transport == "walk"
        assert result.patch.set_fields.adults == 4
        after = PARTY.model_copy(update={"adults": 4, "transport": "walk", "revision": 5})
        receipt = dict(
            request_revision=5, changed_fields=("adults", "transport"), skipped_fields=()
        )
        assert result.confirmed(RUN, after, receipt)
        assert not result.confirmed(RUN, PARTY, receipt)
        assert not result.confirmed(RUN, after, dict(receipt, skipped_fields=("adults",)))
        assert not result.confirmed(RUN, after, dict(receipt, changed_fields=("adults",)))
        assert not result.confirmed(RUN, after.model_copy(update={"child_ages": ()}), receipt)
    assert propose(RUN, PARTY, patch(4, adults=5), UPDATE, today=NOW) is None
    assert propose(RUN, PARTY, patch(3, adults=4), UPDATE, today=NOW) is None


@pytest.mark.parametrize(
    "text",
    [
        "请不要" + UPDATE,
        "之前" + UPDATE,
        "假设" + UPDATE,
        "朋友说" + UPDATE,
        UPDATE + "算了。",
        UPDATE + "其中一人坐车。",
        UPDATE.replace("8岁", "9岁"),
        UPDATE.replace("全程", "第一天"),
        "改成三位成人，全程出租车，或者公交。",
        "把报价单改成四位成人和一名8岁儿童，全程步行。",
    ],
)
def test_do_not_extend_the_authority_of_an_actor(text: str) -> None:
    assert propose(RUN, PARTY, patch(4, adults=4, transport="walk"), text, today=NOW) is None


def test_one_day_is_bound_to_the_immediately_following_run_and_request() -> None:
    actor = patch(2, start_date="2026-11-23", transport="transit")
    result = propose(RUN, DAY, actor, SCHEDULE, prior=PRIOR, today=NOW)
    assert result and result.patch.set_fields.end_date == date(2026, 11, 23)
    for old in (
        Previous(RUN, RUN, 2, PRIOR.text),
        None,
        Previous(OLD, RunContext(RUN.user_id), 2, PRIOR.text),
        Previous(OLD, RUN, 1, PRIOR.text),
        Previous(OLD, RUN, 2, "上回去大阪玩一天。"),
        Previous(OLD, RUN, 2, "大阪游一天，然后住一晚。"),
        Previous(OLD, RUN, 2, "我们去东京玩一天。"),
    ):
        assert propose(RUN, DAY, actor, SCHEDULE, prior=old, today=NOW) is None
    for new in (
        "改去东京。" + SCHEDULE,
        SCHEDULE + "再住一晚。",
        SCHEDULE + "第二天返程。",
        "11月24日，慢节奏。",
        SCHEDULE + "那天有空吗？",
        "11月23日，24日返回。",
        "11月23日，展览开幕。",
        "11月23日，只问展览时间，先不要排。",
        "11月23日，先订两间房。",
        "11月23日，三个人。得住一宿。",
        "11月23日，我说的是开票时间。",
    ):
        assert propose(RUN, DAY, actor, new, prior=PRIOR, today=NOW) is None
    for other in (patch(2, start_date="2026-11-23", end_date="2026-11-26"), patch(2, adults=2)):
        assert propose(RUN, DAY, other, SCHEDULE, prior=PRIOR, today=NOW) is None


@pytest.mark.parametrize("detail", ["少排几个点", "别排太满", "不要太多景点", "慢节奏"])
def test_trip_preferences_do_not_change_the_day_window(detail: str) -> None:
    city = TravelRequest(city="京都", revision=2)
    proposal = propose(
        RUN,
        city,
        patch(2, start_date="2026-11-23"),
        "11月23日，公交。请重新规划。",
        prior=Previous(OLD, RUN, 2, "去京都一日游，" + detail + "。"),
        today=NOW,
    )
    assert proposal and proposal.expected.end_date == date(2026, 11, 23)


def test_transport_must_match_even_if_it_did_not_change() -> None:
    current = PARTY.model_copy(update={"transport": "walk"})
    proposed = propose(RUN, current, patch(4, adults=4), UPDATE + "请重新规划。", today=NOW)
    assert proposed is not None
    report = dict(request_revision=5, changed_fields=["adults"], skipped_fields=[])
    assert proposed.confirmed(RUN, proposed.expected, report)
    assert not proposed.confirmed(OLD, proposed.expected, report)
    assert not proposed.confirmed(
        RUN, proposed.expected.model_copy(update={"transport": "taxi"}), report
    )


@pytest.mark.parametrize(
    "field,value", [("adults", 2), ("transport", "taxi"), ("rooms", 1), ("child_ages", (7,))]
)
def test_day_window_cannot_confirm_a_conflicting_update(field: str, value: object) -> None:
    fields: dict[str, object] = dict(start_date="2026-11-23", adults=4, transport="transit")
    fields[field] = value
    assert (
        propose(
            RUN,
            DAY,
            patch(2, **fields),
            "11月23日，四位成人没有小朋友，公交、慢节奏。请排好行程。",
            prior=PRIOR,
            today=NOW,
        )
        is None
    )


def test_model_tool_candidate_requires_a_dedicated_local_evaluation() -> None:
    from backend.tools.skill_config import SkillConfig

    dsn = "postgresql+psycopg://127.0.0.1/travel_agent_eval_" + "b" * 32
    assert "repair_intent" not in SkillConfig().model_dump()
    policy = SkillConfig(repair_intent=True)
    policy.authorize(evaluation=True, dsn=dsn)
    assert "repair_intent" in policy.versions()
    with pytest.raises(ValueError):
        policy.authorize(evaluation=False, dsn=dsn)
    with pytest.raises(ValueError):
        policy.authorize(evaluation=True, dsn=dsn.replace("127.0.0.1", "remote"))
    with pytest.raises(ValueError):
        policy.model_copy(update={"record_decisions": True}).authorize(evaluation=True, dsn=dsn)


@pytest.mark.parametrize(
    "extra",
    [
        dict(rooms=1),
        dict(lodging_budget_unlimited=True),
        dict(hard_constraints=["必去：大阪城"]),
        dict(soft_constraints=["节奏：慢节奏"]),
    ],
)
def test_correction_must_not_endorse_unrelated_actor_fields(extra: dict[str, object]) -> None:
    assert propose(RUN, PARTY, patch(4, **extra), UPDATE, today=NOW) is None
