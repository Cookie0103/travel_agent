"""仅供评测的基线/单因素配置；parent守卫与SDK worker共享工具集合。"""

from pathlib import Path
from typing import Literal, get_args

from backend.agent.persona import JudgeKind, load_persona, travel_prompt
from backend.domain.tool_facts import SkillName
from backend.tools.contracts import ToolDefinition, repair_rounds, with_repair_rounds
from backend.tools.search import DEFINITIONS as SEARCH_DEFINITIONS
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import DEFINITIONS as TRAVEL_DEFINITIONS
from backend.tools.workflow import WorkflowName

type EvaluationVariant = Literal[
    "full", "no_tools", "no_skills", "no_preferences", "no_repairs", "no_compaction", "baseline_b2"
]


def validate_variant(
    variant: EvaluationVariant,
    *,
    database: bool,
    workflow: WorkflowName | None,
    judge: bool = False,
) -> None:
    if variant not in get_args(EvaluationVariant.__value__):
        raise ValueError("未知评测配置")
    if variant != "full" and (workflow or judge):
        raise ValueError("评测对照不能混用固定workflow或语气评审")
    if variant not in {"full", "no_tools"} and not database:
        raise ValueError("业务评测对照需要数据库")


def skill_placement_prompt(skills: SkillConfig, validations: int | None) -> str:
    if skills.placement == "model_load":
        _, persona = load_persona()
        text = Path(__file__).with_name("pre_e1_travel_prompt.txt").read_text(encoding="utf-8")
        rounds = repair_rounds(validations)
        return (
            persona
            + "\n\n"
            + text.replace(
                "首次校验后最多3轮",
                "首次校验后按反馈修复" if rounds is None else f"首次校验后最多{rounds}轮",
            )
        )
    prompt = travel_prompt(repair_rounds(validations))
    if skills.placement == "layered":
        return prompt
    prompt = "\n".join(
        line
        for line in prompt.split("\n")
        if not line.startswith(("低频场景先load_skill", "比较已查到的酒店"))
    ).replace(
        "顶层skill_instructions是服务端附带的工具步骤，可按本轮条件使用。",
        "按以下 Skill 中与本轮条件相关的说明处理。",
    )
    bodies = [
        with_repair_rounds(skills.path(name).read_text(encoding="utf-8"), validations)
        for name in get_args(SkillName)
    ]
    return prompt + "\n" + "\n\n".join(bodies)


def judge_combo_invalid(
    judge_kind: JudgeKind,
    persona_judge: bool,
    *,
    database: bool,
    supplier: bool,
    workflow: bool,
) -> bool:
    """评审组合的唯一规则：content 需显式评审开关；开启评审不携带数据库、供应商或固定流程。"""
    return (judge_kind != "persona" and not persona_judge) or (
        persona_judge and any((database, supplier, workflow))
    )


def evaluation_definitions(
    variant: EvaluationVariant, *, database: bool
) -> tuple[ToolDefinition, ...]:
    if variant == "no_tools":
        return ()
    definitions = TRAVEL_DEFINITIONS if database else SEARCH_DEFINITIONS
    return tuple(d for d in definitions if variant != "no_skills" or d.name != "load_skill")


def evaluation_metadata(
    variant: EvaluationVariant,
    *,
    live: bool,
    database: bool,
    workflow: WorkflowName | None,
) -> dict[str, object]:
    """运行manifest和离线比较共用声明，避免实验组定义漂移。"""
    validate_variant(variant, database=database, workflow=workflow)
    return {
        "evaluation_variant": variant,
        "comparison_group": "not_applicable_fixture"
        if not live
        else "search_only"
        if not database
        else "B1"
        if workflow
        else {"full": "B3", "no_tools": "B0", "baseline_b2": "B2"}.get(variant, "single_factor"),
        "automatic_compaction": "verified_versions_env"
        if variant in {"no_compaction", "baseline_b2"}
        else "sdk_default"
        if live
        else "not_applicable_fixture",
        "sdk_resume_enabled": live and database and variant == "full",
        "workflow": workflow or "autonomous",
    }
