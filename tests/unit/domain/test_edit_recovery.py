"""候选策略不能改变授权、跳过终止或访问隐藏观测。"""

import pytest
from pydantic import ValidationError

from backend.domain.edit_recovery import Program, State
from backend.tools.skill_config import SkillConfig


def test_bounded_program_and_eval_only() -> None:
    for rules in [
        [("any", "save")],
        [("city", "anchor")],
        [("any", "inbound")] * 9,
        [("need", "both"), ("need", "outbound")],
    ]:
        with pytest.raises(ValidationError):
            Program.model_validate({"rules": rules})
    cfg = SkillConfig(edit_recovery=Program.model_validate({"rules": [("need", "both")]}))
    db = "postgresql://localhost/travel_agent_eval_" + "a" * 32
    cfg.authorize(evaluation=True, dsn=db)
    for evaluation, dsn in ((False, db), (True, "postgresql://localhost/travel_agent")):
        with pytest.raises(ValueError):
            cfg.authorize(evaluation=evaluation, dsn=dsn)
    with pytest.raises(ValueError):
        cfg.model_copy(update={"stay_window": True}).authorize(evaluation=True, dsn=db)
    assert "edit_recovery" not in SkillConfig().model_dump()


def test_no_new_facts_ends_the_program() -> None:
    state = State(drift=False, missing=(True, False), available=(False, False), gaps=(20, 10))
    plan = Program.model_validate({"rules": [("need", "reuse"), ("need_in", "outbound")]})
    assert plan.choose(state) == "stop"


@pytest.mark.parametrize(
    "text",
    [
        "第一天上午我想换一个景点，不要换成合成地点4，保留原时段，别的都不动。",
        "只把第一天上午的景点换成合成地点4。不要保留原时段，改晚半小时。",
        "只把第一天上午的景点换成合成地点4。不用保留备注。",
        "如果第一天上午的景点换成合成地点4，保留原时段和备注，先查路线，别动草稿。",
        "只把第一天上午的景点换成合成地点4。保留原时段和备注，先别动，等我确认。",
        "只把第一天上午的景点换成合成地点4。保留原时段和备注，这样可以吗？",
    ],
)
def test_never_repair_unconfirmed_text(text: str) -> None:
    from backend.domain.draft_edits import edit_goal
    from backend.domain.edit_recovery import _explicit_replacement

    assert not _explicit_replacement(text)
    if "不用保留备注" in text:
        goal = edit_goal(text)
        assert not goal or not goal.keep_note
