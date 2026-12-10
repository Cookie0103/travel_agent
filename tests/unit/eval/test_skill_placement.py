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


@pytest.mark.parametrize(
    ("name", "tool", "data", "irrelevant"),
    [
        (
            "hotel-comparison",
            "present_travel_result",
            {"component": "hotel_comparison", "cards": [{"name": "旅馆"}]},
            {"component": "hotel_comparison", "cards": []},
        ),
        (
            "draft-review",
            "stage_plan_change",
            {"validation": {"status": "conflict"}},
            {"validation": {"status": "complete"}},
        ),
        (
            "draft-review",
            "stage_plan_change",
            {"validation": {"status": "partial"}},
            {},
        ),
        ("trip-intake", "update_conversation_state", {"trip_ask_card": "issued"}, {}),
        ("trip-intake", "update_conversation_state", {"trip_ask_card": "pending"}, {}),
        (
            "day-planning",
            "update_conversation_state",
            {"trip_ask_card": "none", "ready_tasks": ["itinerary"]},
            {"trip_ask_card": "pending", "ready_tasks": ["itinerary"]},
        ),
        (
            "preference-memory",
            "stage_plan_change",
            {"memory_choices": ["card"]},
            {"memory_choices": []},
        ),
    ],
)
def test_scenario_body_reaches_model_only_at_the_matching_step(
    name: str, tool: str, data: dict[str, object], irrelevant: dict[str, object]
) -> None:
    executor = object.__new__(TravelToolExecutor)
    executor.skill_config = SkillConfig()
    executor.loaded_skills = set()
    executor.max_validations = 4
    loader = next(d for d in DEFINITIONS if d.name == "load_skill")
    properties = loader.schema["properties"]
    assert isinstance(properties, dict) and name in properties["name"]["enum"]
    assert name in loader.description
    result = ToolResult(data)
    for other_tool, other_result in (
        ("search_content", result),
        (tool, ToolResult(irrelevant)),
        (tool, ToolResult(data, code="blocked")),
    ):
        other = executor._with_signalled_skills(other_tool, other_result)
        assert name not in {usage.name for usage, _ in other.attached_skills}
    receipt = executor._with_signalled_skills(tool, result)
    [(usage, text)] = receipt.attached_skills
    assert usage.name == name and text not in skill_placement_prompt(executor.skill_config, 4)
    assert receipt.payload()["skill_instructions"] == [
        {"name": name, "sha256": usage.sha256, "instructions": text}
    ]
    assert "skill_instructions" not in receipt.payload(include_skills=False)
    assert not executor._with_signalled_skills(tool, result).attached_skills


def test_full_tool_receipt_defers_skill_without_marking_it_loaded() -> None:
    executor = object.__new__(TravelToolExecutor)
    executor.skill_config = SkillConfig()
    executor.loaded_skills = set()
    executor.max_validations = 4
    signal: dict[str, object] = {"trip_ask_card": "none", "ready_tasks": ["itinerary"]}
    tool = next(d for d in DEFINITIONS if d.name == "update_conversation_state")
    full = ToolResult({**signal, "message": "旅" * (tool.max_result_chars - 300)})
    assert executor._with_signalled_skills(tool.name, full) is full
    assert "day-planning" not in executor.loaded_skills
    assert executor._with_signalled_skills(tool.name, ToolResult(signal)).attached_skills
