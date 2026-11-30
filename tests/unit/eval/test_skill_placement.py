"""只在评测库改变 Skill 提示、工具和服务端附带。"""

from pathlib import Path
from typing import get_args

import pytest

from backend.agent.persona import load_persona
from backend.domain.tool_facts import SkillName
from backend.providers.claude_agent.evaluation import skill_placement_prompt
from backend.tools.contracts import ToolResult
from backend.tools.skill_config import SkillConfig, SkillPlacement
from backend.tools.travel import DEFINITIONS, TravelToolExecutor, skill_definitions


@pytest.mark.parametrize(("placement", "load_tool"), [("all_inline", False), ("model_load", True)])
def test_placement_changes_prompt_tool_and_attachment_together(
    placement: SkillPlacement, load_tool: bool
) -> None:
    skills = SkillConfig(placement=placement)
    suite = "postgresql://localhost/travel_agent_eval_aa11cc22aa11cc22aa11cc22aa11cc22"
    skills.authorize(evaluation=True, dsn=suite)
    with pytest.raises(ValueError, match="专用本地评测库"):
        skills.authorize(evaluation=False, dsn=suite)

    prompt = skill_placement_prompt(skills, 4)
    bodies = [skills.path(kind).read_text(encoding="utf-8") for kind in get_args(SkillName)]
    if placement == "all_inline":
        assert all(body in prompt for body in bodies)
        assert "load_skill" not in prompt
    else:
        _, persona = load_persona()
        archived = Path(skill_placement_prompt.__code__.co_filename).with_name(
            "pre_e1_travel_prompt.txt"
        )
        assert prompt == persona + "\n\n" + archived.read_text(encoding="utf-8")
        assert all(body not in prompt for body in bodies)
        assert "先load_skill" in prompt
    assert any(d.name == "load_skill" for d in skill_definitions(DEFINITIONS, skills)) is load_tool

    executor = object.__new__(TravelToolExecutor)
    executor.skill_config = skills
    executor.loaded_skills = set()
    executor.max_validations = 4
    signal = ToolResult({}, detail=("repair_limit",))
    assert executor._with_signalled_skills("stage_plan_change", signal) is signal
    executor.skill_config = SkillConfig()
    assert executor._with_signalled_skills("stage_plan_change", signal).attached_skills
