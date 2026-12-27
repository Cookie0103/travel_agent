"""评测策略唯一装配点。policy 是 P-365，历史分支仅用于复原已有实验。"""

import hashlib
import json

from backend.domain.commitments import APPROVED
from backend.domain.edit_recovery import Program
from backend.tools.skill_config import SkillConfig
from eval.evolve.party import learn
from eval.v3.cases import ROOT

LOCK = "ad9871a2775bca9e8ff29d2a893804516f7207dec0a744f537d0ef626132b55c"


def _checked(skills: SkillConfig) -> SkillConfig:
    # 只验证评测配置的组合，不连接数据库。执行时仍会校验实际 DSN。
    skills.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return skills


def policy() -> SkillConfig:
    """局改、同行、必去、空搜、分派与暂存前意图补齐。"""
    skills = followup_policy().model_copy(update={"repair_intent": True})
    return _checked(skills)


def followup_policy() -> SkillConfig:
    from backend.tools.dispatch import Dispatch
    from eval.evolve.hotel_followup import learn as display
    from eval.evolve.visit_clause import learn as clause

    skills = monthly_policy().model_copy(
        update={"dispatch": Dispatch(clause=clause(), display=display())}
    )
    return _checked(skills)


def monthly_policy() -> SkillConfig:
    from eval.evolve.lookup_program import experiment
    from eval.evolve.visit_search import learn as learn_visits

    lookup = experiment()
    if not lookup.approved_for_review:
        raise ValueError("空搜候选被反例淘汰")
    skills = SkillConfig(
        edit_recovery=candidate(),
        party_actions=learn(),
        visit_program=learn_visits(),
        lookup_program=lookup.candidate,
    )
    return _checked(skills)


def reliability_policy() -> SkillConfig:
    from eval.evolve.party_clause import learn as clauses

    policy = followup_policy()
    assert policy.dispatch is not None
    updated = policy.model_copy(
        update={"dispatch": policy.dispatch.model_copy(update={"party": clauses()})}
    )
    return _checked(updated)


def treatment() -> SkillConfig:
    return SkillConfig(
        edit_recovery=candidate(),
        party_actions=("no_children", "age_in_trip"),
        visit_steps=APPROVED,
    )


def candidate() -> Program:
    blob = (
        (ROOT / "docs/phase2/evolution/edit-program/v3.json").read_bytes().replace(b"\r\n", b"\n")
    )
    result = json.loads(blob)
    if hashlib.sha256(blob).hexdigest() != LOCK or result["fallback"]:
        raise ValueError("候选版本有变或未通过离线验证")
    return Program.model_validate({"rules": result["search"]})
