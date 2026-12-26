from collections import Counter
from datetime import date
from itertools import product
from pathlib import Path

import pytest

from backend.domain.travel_request import TravelRequest
from backend.tools.intake import Intake, evidence
from backend.tools.skill_config import SkillConfig
from eval.evolve.intake import choose, search
from scripts.live.quartet import check_receipts
from scripts.live.quartet_worker import config, schedule, tasks


def test_intervention_selection_and_holdout_separation() -> None:
    runs = search()
    assert len(runs) == 16 and len({r.program for r in runs}) == 16
    best = choose(runs)
    winner = next(r for r in runs if r.program == best)
    assert (winner.stable, winner.fixed, winner.controls, winner.wrong) == (3, 9, 72, 0)
    assert config("on").intake == best
    assert all(config(a) == SkillConfig() for a in ("a", "b", "off"))
    dsn = "postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32
    config("on").authorize(evaluation=True, dsn=dsn)
    with pytest.raises(ValueError):
        config("on").authorize(evaluation=False, dsn=dsn)
    with pytest.raises(ValueError):
        SkillConfig(intake=Intake(child=True)).authorize(evaluation=True, dsn=dsn)


@pytest.mark.parametrize("history", [True, False])
def test_paired_block_design(history: bool) -> None:
    arms = ("a", "b", "off", "on") if history else ("off", "on")
    cases = tasks()
    assert len({c.seed_id for c in cases}) == 2
    assert Counter((a, c.case_id, n) for a, c, n in schedule(history)) == Counter(
        product(arms, [c.case_id for c in cases], range(1, 4))
    )
    for c, (city, adults) in zip(cases, [("东京", 2), ("福冈", 1)], strict=True):
        text = c.user_script[3].say
        assert text
        assert len(evidence(text, date(2026, 10, 24), TravelRequest(city=city, adults=adults))) == 4


def test_no_background_extractor_in_earliest_arm() -> None:
    trial = dict(
        arm="a", memory_requests=0, requests=12, party_observation=dict(observed_requests=12)
    )
    check_receipts(trial)
    with pytest.raises(ValueError):
        check_receipts(dict(trial, memory_requests=1))


def test_opportunity_is_prewrite_and_distinct_from_an_executed_action(tmp_path: Path) -> None:
    from scripts.live.quartet import opportunities

    path = tmp_path / "log"
    entry = 'TRACE {"ev":"intake_inspected","policy":"test","blocked":false,"missing":["rooms"]}\n'
    path.write_text(
        entry * 2 + "TRIAL 1\n" + entry.replace('["rooms"]', "[]") + "TRIAL 2\n", encoding="utf-8"
    )
    assert opportunities(path, [dict(arm="on")] * 2, "test") == dict(
        inspected_updates=3, repairable_updates=2, repairable_sessions=1, fields={"rooms": 2}
    )
    with pytest.raises(ValueError):
        opportunities(path, [dict(arm="off")] * 2, "test")


def test_missing_history_stops_before_spending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.live import quartet

    monkeypatch.setattr(quartet, "DIRECTORY", tmp_path / "missing")
    with pytest.raises(ValueError, match="历史工作树"):
        quartet.register(True)
