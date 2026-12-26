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


def test_followup_registration_is_frozen_and_disjoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from decimal import Decimal

    from backend.providers.claude_agent.budget import phase2_limits
    from backend.tools.hotel_followup import Program
    from scripts.live.triangle import FOLLOWUP, PILOT, followup_policy

    assert len(set(schedule(FOLLOWUP.cases()))) == 108
    assert not {c.seed_id for c in FOLLOWUP.cases()} & {c.seed_id for c in PILOT.cases()}
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", FOLLOWUP.protocol)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", PILOT.cap)
    assert phase2_limits() == (Decimal("210"), Decimal("215"))
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", FOLLOWUP.cap)
    assert phase2_limits() == (Decimal("269"), Decimal("273"))
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", PILOT.protocol)
    assert phase2_limits() == (Decimal("210"), Decimal("215"))

    policy = followup_policy()
    assert policy.dispatch is not None
    assert policy.model_copy(update={"dispatch": None}) == monthly_policy()
    reloaded = SkillConfig.model_validate_json(policy.model_dump_json())
    reloaded.authorize(evaluation=True, dsn=DSN)
    with pytest.raises(ValueError):
        reloaded.authorize(evaluation=False, dsn=DSN)
    with pytest.raises(ValueError):
        reloaded.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent")
    for bad in (
        {"dispatch": policy.dispatch.model_copy(update={"display": Program("full")})},
        {"visit_program": None},
        {"lookup_program": None},
        {"edit_recovery": None},
    ):
        with pytest.raises(ValueError):
            policy.model_copy(update=bad).authorize(evaluation=True, dsn=DSN)


def test_reliability_panel_uses_new_journeys_and_a_frozen_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from backend.providers.claude_agent.budget import phase2_limits
    from backend.tools.party_clause import PartyProgram
    from scripts.live.triangle import RELIABILITY, followup_policy, reliability_policy

    selected = RELIABILITY.cases()
    assert len(set(schedule(selected))) == 162
    assert not {r.seed_id for r in selected} & {r.seed_id for r in sample(24)}
    policy = reliability_policy()
    assert policy.dispatch and policy.dispatch.party
    assert policy.versions()["dispatch"] != followup_policy().versions()["dispatch"]
    SkillConfig.model_validate_json(policy.model_dump_json()).authorize(evaluation=True, dsn=DSN)
    rejected = policy.dispatch.model_copy(update={"party": PartyProgram()})
    with pytest.raises(ValueError):
        policy.model_copy(update={"dispatch": rejected}).authorize(evaluation=True, dsn=DSN)
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", RELIABILITY.protocol)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "273")
    assert phase2_limits() == (Decimal(210), Decimal(215))
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", RELIABILITY.cap)
    assert phase2_limits() == (Decimal(290), Decimal(292))
