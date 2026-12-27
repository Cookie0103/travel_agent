"""单批回归只使用旧编号，确认分母、预算和重复入场保护。"""

from decimal import Decimal
from pathlib import Path

import pytest

from backend.providers.claude_agent import budget
from backend.providers.claude_agent.paid_eval import PaidStage
from eval.v3 import regression
from eval.v3.run import TrialConfig
from scripts.live.rsi_regression import policy, registration, schedule
from scripts.live.rsi_sample import write_once


def test_named_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRAVEL_HISTORY_BATCH", raising=False)
    default = budget.phase2_limits()
    monkeypatch.setattr(budget, "REGRESSION_RETIRED", False)
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", budget.REGRESSION_BATCH)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "289.13670177")
    assert budget.phase2_limits() == default
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "289.13670176")
    assert budget.phase2_limits() == (budget.REGRESSION_CAP,) * 2
    assert budget.REGRESSION_CAP - budget.REGRESSION_START == 6
    monkeypatch.setattr(budget, "REGRESSION_RETIRED", True)
    assert budget.phase2_limits() == default


def test_one_chance_per_registered_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks, skills = schedule(), policy()
    manifest = registration(tasks, skills)
    assert len(tasks) == 36 and len({c.seed_id for c, _ in tasks}) == 12
    assert manifest["delivery"] == "delivery-v1"
    assert set(skills.versions()) == {
        "visits",
        "party",
        "dispatch",
        "edit_recovery",
        "lookup",
        "repair_intent",
    }
    dsn = "postgresql://127.0.0.1/travel_agent_eval_" + "1" * 32
    with pytest.raises(ValueError):
        skills.authorize(evaluation=False, dsn=dsn)
    with pytest.raises(ValueError):
        skills.model_copy(update={"record_decisions": True}).authorize(evaluation=True, dsn=dsn)
    monkeypatch.setattr(regression, "DIRECTORY", tmp_path)
    monkeypatch.setattr(budget, "REGRESSION_RETIRED", False)
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", budget.REGRESSION_BATCH)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(budget.REGRESSION_CAP))
    write_once(tmp_path / "registration.json", manifest)
    stage = PaidStage(budget.REGRESSION_BATCH, 36, tmp_path / "paid.jsonl")
    meta = dict(trial_group=stage.stage, run_name=stage.stage, git_sha=manifest["tree"])
    ledger = budget.Budget(tmp_path / "cost", tmp_path / "old", Decimal(6), phase2=True)
    cfg = TrialConfig(True, False, tmp_path, meta, ledger, skills=skills, paid_stage=stage)
    with pytest.raises(ValueError):
        regression.check_trial(*tasks[1], cfg)
    regression.check_trial(*tasks[0], cfg)
    with pytest.raises(FileExistsError):
        regression.check_trial(*tasks[0], cfg)
    stage.note_trial(f"{stage.stage}:{tasks[0][0].case_id}:1", infra=False)
    regression.check_trial(*tasks[1], cfg)


def test_live_entry_stays_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from scripts.live.rsi_regression import main

    assert budget.REGRESSION_RETIRED
    monkeypatch.setattr(sys, "argv", ["rsi_regression", "--live"])
    with pytest.raises(SystemExit, match="禁止重跑"):
        main()


def test_public_results_require_original_repeats_and_denominators() -> None:
    import json

    from scripts.devtools.rsi_regression_review import ARCHIVE, everyday, report, summarize

    reviewed = report()
    assert reviewed["blocks"] == ["known_cases_only", "paid_batch_closed"]
    assert Decimal(reviewed["whole_batch_cost_cny"]) <= 6
    rows = json.loads(ARCHIVE.read_bytes())["trials"]
    assert reviewed["sessions"] == 18 and reviewed["journeys"] == 6
    assert set(reviewed["trials"]) == {
        c.case_id for c, _ in schedule() if c.difficulty in {"routine", "moderate"}
    }
    assert everyday([dict(r, delivered=False) for r in rows])["stable"] == 0
    assert everyday([dict(r, delivered=True) for r in rows])["stable"] == 6
    summary = summarize(rows)
    totals = summary["delivered"]["metrics"]
    assert totals["original"]["stable"] == 6 and totals["previous"]["stable"] == 5
    assert totals["current"]["sessions"] == 36
    assert totals["current"]["stable"] == sum(
        all(r["delivered"] for r in rows if r["case_id"] == case)
        for case in {r["case_id"] for r in rows}
    )
    with pytest.raises(ValueError):
        summarize(rows[:-1])
    with pytest.raises(ValueError):
        summarize([rows[1], *rows[1:]])
    with pytest.raises(ValueError):
        summarize([dict(rows[0], delivered=1), *rows[1:]])
