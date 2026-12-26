"""独立旅程与策略准入。仅本地，不连接供应商。"""

import pytest

from backend.domain.visit_policy import VisitProgram
from backend.tools.lookup_program import LookupProgram
from backend.tools.skill_config import SkillConfig
from eval.v3.monthly import sample
from eval.v3.triangle import schedule
from scripts.live.triangle import monthly_policy

DSN = "postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32


def test_pilot_locked_and_default_off() -> None:
    plan = schedule(sample(12))
    assert len(plan) == len(set(plan)) == 108
    policy = monthly_policy()
    assert SkillConfig().versions() == {}
    assert set(policy.versions()) == {"edit_recovery", "party", "visits", "lookup"}
    reloaded = SkillConfig.model_validate_json(policy.model_dump_json())
    assert reloaded == policy
    reloaded.authorize(evaluation=True, dsn=DSN)
    for evaluation, dsn in [(False, DSN), (True, "postgresql://127.0.0.1/travel_agent")]:
        with pytest.raises(ValueError):
            reloaded.authorize(evaluation=evaluation, dsn=dsn)
    for bad in (
        dict(lookup_program=LookupProgram("probe", "probe")),
        dict(visit_program=VisitProgram()),
        dict(visit_steps=("register",)),
        dict(edit_recovery=None),
        dict(party_actions=()),
        dict(variant="no_skills"),
        dict(lookup_program=None),
    ):
        with pytest.raises(ValueError):
            policy.model_copy(update=bad).authorize(evaluation=True, dsn=DSN)
