from dataclasses import replace

import pytest
from sqlalchemy import URL

from backend.persistence.temporary import temporary_database
from backend.providers.routes_fixture import load_routes
from eval.core.database import database_evaluation, selector_runner
from scripts.devtools.rsi_stage_sample import sample

pytestmark = pytest.mark.integration


def test_first_and_final_stages_replay_without_mutating_the_draft(postgres_url: URL) -> None:
    async def check(url: URL) -> None:
        async with database_evaluation(url) as business:
            run = await sample(business, load_routes()[0][0], reverse=False, scenario="tight")
            assert run.before.verify() == run.before.report
            assert run.final.verify() == run.final.report
            assert run.before.report.status == "conflict"
            assert run.before.state.proposal != run.final.state.proposal
            with pytest.raises(ValueError):
                replace(run.before, state=replace(run.before.state, records=())).verify()
            with pytest.raises(ValueError):
                replace(run.before, report=run.final.report).verify()

    with temporary_database(postgres_url, "eval") as db, selector_runner() as runner:
        runner.run(check(db))


def test_sample_guard_runs_before_database_or_supplier_access() -> None:
    from unittest.mock import Mock

    from eval.core.database import DatabaseEvaluation

    business = Mock(spec=DatabaseEvaluation)
    business.dsn.return_value = "postgresql://localhost/travel_agent"
    with selector_runner() as runner, pytest.raises(ValueError, match="只允许本机"):
        runner.run(sample(business, load_routes()[0][0], reverse=False, scenario="late"))
    business.prepare.assert_not_called()


def test_declared_visit_is_rechecked_without_inserting_a_duplicate(postgres_url: URL) -> None:
    from scripts.devtools.rsi_stage_sample import visit_probe

    async def check(url: URL) -> None:
        async with database_evaluation(url) as business:
            rates = load_routes()[0]
            result = await visit_probe(business, (rates[0], rates[2]))
            for name in ("off", "fixed", "learned"):
                assert result["unchanged"]["direct"][name]["first"] == {"absent": 4}
            for mode in ("unchanged", "new"):
                assert result[mode]["direct"]["explicit"]["first"] == {"verified": 2, "conflict": 2}
                assert result[mode]["pace"]["explicit"]["first"] == {"verified": 2, "conflict": 2}
                assert result[mode]["deferred"]["explicit"]["first"] == {"absent": 4}
            result = result["new"]
            for name in ("fixed", "learned"):
                assert result["direct"][name]["final"] == {"verified": 2, "conflict": 2}
            assert result["direct"]["off"]["final"] == {"absent": 4}
            assert result["pace"]["learned"]["final"] == {"verified": 2, "conflict": 2}
            # 冻结的旧登记器误写暂缓项，保留失败证据，不允许据此发布。
            assert result["deferred"]["fixed"]["final"] == {"verified": 2, "conflict": 2}
            assert result["deferred"]["learned"]["final"] == {"absent": 4}

    with temporary_database(postgres_url, "eval") as db, selector_runner() as runner:
        runner.run(check(db))


def test_learned_program_only_replays_the_committed_two_arms(postgres_url: URL) -> None:
    from eval.evolve.visit_revision import experiment
    from scripts.devtools.rsi_comparison import registration

    program, actions, _ = experiment()
    with temporary_database(postgres_url, "eval") as db, selector_runner() as runner:
        results = runner.run(registration(db, program, actions))
    for part in results.values():
        assert set(part) == {"before", "evolved"}
        assert part["before"]["final"] == {"absent": 16}
        assert sum(part["evolved"]["final"].values()) == 16
    assert results["deferred"]["evolved"]["final"] == {"absent": 16}
    assert results["pace"]["evolved"]["final"] == {"verified": 12, "conflict": 4}
