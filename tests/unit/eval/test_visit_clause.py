"""只允许明确的本人要求。开馆时间的不确定性不能当作整次出行的不确定性。"""

import pytest

from backend.domain.travel_request import TravelRequest
from backend.domain.visit_clause import ClauseProgram, recover_clause
from eval.evolve.visit_clause import experiment
from eval.evolve.visit_replay import DAY, INITIAL, OMITTED


@pytest.fixture(scope="module")
def program() -> ClauseProgram:
    candidate, report = experiment()
    assert not report["fallback"] and not report["approved_for_production"]
    return candidate


@pytest.mark.parametrize(
    "text",
    [
        "我坚持去清水寺。",
        "清水寺一定去，开门时间不确定。",
        "我们一定去清水寺。请帮我核实一下营业时间。",
        "京都两天，两人，清水寺必去，不过开馆时间还不确定。",
        "开放时间不确定。坚持去清水寺！",
        "一定去清水寺，开门时间还不确定，帮我确认一下。",
        "营业时间可能有变，清水寺必须去。",
    ],
)
def test_exact_commitment(text: str, program: ClauseProgram) -> None:
    from backend.tools.grounding import grounded_fields

    alt, labels = recover_clause(OMITTED, text, INITIAL, DAY, program)
    assert labels == ("必去：清水寺",)
    assert "hard_constraints" in grounded_fields(alt, alt.explicit_fields, text, INITIAL, today=DAY)
    assert recover_clause(OMITTED, text, INITIAL, DAY, ClauseProgram()) == (OMITTED, ())
    assert recover_clause(OMITTED, text, TravelRequest(revision=2), DAY, program)[0] is OMITTED


@pytest.mark.parametrize(
    "text",
    [
        "我不坚持去清水寺。",
        "朋友坚持去清水寺。",
        "听说清水寺一定去。",
        "朋友说，清水寺一定去，开门时间不确定。",
        "朋友说：“一定去清水寺”，开放时间不确定。",
        "如果开放，清水寺一定去。",
        "清水寺一定去，开门时间不确定就放弃。",
        "坚持去清水寺，除非景点不开。",
        "清水寺必去，是否能去不确定。",
        "清水寺一定去？",
        "一定去清水寺，还是取消吧。",
        "一定去清水寺，先别列为必去。",
        "开馆时间不确定，坚持去清水寺，等我确认再登记。",
        "开馆时间不确定，清水寺必去，先别加。",
        "明天不确定，清水寺必去。",
        "一定去清水寺或金阁寺。",
        "一定去清水寺附近的酒店。",
        "我坚持去清水寺，金阁寺一定去。",
        "不一定去清水寺，开门时间不确定。",
        "下次一定去清水寺。",
        "清水寺一定去，营业时间不确定，先只查酒店。",
        "不确定过两天，一定去清水寺。",
        "抽空去清水寺一定去。",
        "你觉得清水寺一定去。",
        "路线介绍写清水寺一定去。",
        "天气好清水寺一定去。",
        "天气允许清水寺一定去。",
        "时间有余去清水寺一定去。",
        "我们坚持去关门的清水寺。",
        "同伴要求清水寺一定去。",
        "一定去清水寺还是浅草寺。",
        "一定去清水寺而非金阁寺。",
        "下回清水寺一定去。",
        "一定去几座寺。",
        "坚持去清水寺，帮我确认一下。",
        "票便宜清水寺一定去。",
        "天气好清水寺必去，营业时间不确定。",
        "下雨清水寺一定去。",
        "姐姐清水寺一定去。",
        "票价低清水寺一定去。",
        "游客称清水寺一定去。",
    ],
)
def test_abstain(text: str, program: ClauseProgram) -> None:
    assert recover_clause(OMITTED, text, INITIAL, DAY, program) == (OMITTED, ())


def test_no_conflicting_actor_visit_or_expanded_delete(program: ClauseProgram) -> None:
    from backend.domain.travel_request import ConversationRequestPatch

    for extra in (
        {"set": {"hard_constraints": ["必去：浅草寺"]}},
        {"set": {"city": "京都"}, "clear": ["hard_constraints"]},
        {
            "set": {"hard_constraints": []},
            "explicit_fields": ["hard_constraints"],
            "remove_hard_constraints": ["房型：禁烟"],
        },
    ):
        actor = ConversationRequestPatch.model_validate({"expected_revision": 0, **extra})
        assert recover_clause(actor, "坚持去清水寺。", INITIAL, DAY, program) == (actor, ())


def test_ambiguity_veto_even_if_place_is_valid_elsewhere(program: ClauseProgram) -> None:
    # 保留短名单独表达，长名须有明确起点。未新增单独目录检索。
    for text in ("奈良公园一定去。", "营业时间不确定，吉卜力美术馆必去。"):
        assert recover_clause(OMITTED, text, INITIAL, DAY, program) == (OMITTED, ())
    assert recover_clause(OMITTED, "坚持去吉卜力美术馆。", INITIAL, DAY, program)[1]
