"""P-359 单次开发采样不能沿用旧批次额度、读取预留题或开启产品采集。"""

from decimal import Decimal
from pathlib import Path

import pytest

from backend.providers.claude_agent import budget
from backend.tools.skill_config import SkillConfig


def test_allowance_is_for_one_named_development_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRAVEL_HISTORY_BATCH", raising=False)
    monkeypatch.delenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", raising=False)
    normal = budget.phase2_limits()
    monkeypatch.setattr(budget, "SAMPLE_RETIRED", False)
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", budget.SAMPLE_BATCH)
    assert budget.phase2_limits() == normal
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "284.53372885")
    assert budget.phase2_limits() == normal
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "284.53372884")
    assert budget.phase2_limits() == (Decimal("284.53372884"),) * 2
    assert budget.SAMPLE_CAP - budget.SAMPLE_START == 2
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", budget.LINK_BATCH)
    assert budget.phase2_limits() == normal


def test_capture_rejects_product_and_other_experiments() -> None:
    config = SkillConfig(record_decisions=True)
    dsn = "postgresql://127.0.0.1/travel_agent_eval_" + "1" * 32
    config.authorize(evaluation=True, dsn=dsn)
    with pytest.raises(ValueError):
        config.authorize(evaluation=False, dsn=dsn)
    with pytest.raises(ValueError):
        config.authorize(evaluation=True, dsn="postgresql://localhost/travel_agent")
    with pytest.raises(ValueError):
        SkillConfig(record_decisions=True, record_reflection=True).authorize(
            evaluation=True, dsn=dsn
        )
    assert "record_decisions" not in SkillConfig().model_dump()


def test_claim_before_any_request_is_unique_and_bound_to_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.providers.claude_agent.paid_eval import PaidStage
    from eval.v3 import decision_sample as sample
    from eval.v3.run import TrialConfig
    from scripts.live.rsi_sample import registration

    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", budget.SAMPLE_BATCH)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(budget.SAMPLE_CAP))
    monkeypatch.setattr(budget, "SAMPLE_RETIRED", False)
    monkeypatch.setattr(sample, "DIRECTORY", tmp_path)
    folder = tmp_path / "reflection"
    folder.mkdir()
    meta = dict(trial_group=budget.SAMPLE_BATCH, run_name=budget.SAMPLE_BATCH)
    ledger = budget.Budget(tmp_path / "cost", tmp_path / "old", Decimal(2), phase2=True)
    ledger.check_authorization()
    stage = PaidStage(budget.SAMPLE_BATCH, 8, tmp_path / "paid.jsonl")
    cfg = TrialConfig(True, False, folder, meta, ledger, paid_stage=stage)
    first = sample.cases("reflection")[0]
    assert len(registration()["schedule"]) == 8
    with pytest.raises(ValueError):
        sample.check_case(first, 1, cfg)
    cfg.skills = SkillConfig(record_decisions=True)
    with pytest.raises(ValueError):
        sample.check_case(first, 2, cfg)
    with pytest.raises(ValueError):
        sample.check_case(sample.cases("validation")[0], 1, cfg)
    cfg.cloud = True
    with pytest.raises(ValueError):
        sample.check_case(first, 1, cfg)
    cfg.cloud = False
    sample.check_case(first, 1, cfg)
    with pytest.raises(FileExistsError):
        sample.check_case(first, 1, cfg)


def test_p338_multiple_failures_do_not_count_as_multiple_repairs() -> None:
    from scripts.devtools.rsi_sample_review import reference

    assert reference() == {
        "source": "P-338 legacy",
        "wins": [5, 1, 0, 6],
        "failed": 17,
        "multiple": 14,
        "coverage_and_conflict": 10,
        "also_no_draft": 6,
    }


def test_reject_broken_ledger_before_using_proposals(tmp_path: Path) -> None:
    import json

    from scripts.devtools.rsi_sample_review import Ledger

    path = tmp_path / "rf-main-01-a.inputs"
    path.write_bytes(b"")
    ledger = Ledger()
    path.with_suffix(".started").write_text(
        json.dumps(dict(count=ledger.requests, total=str(ledger.total))), encoding="utf-8"
    )
    path.with_suffix(".result").write_text(
        json.dumps(dict(case_id="another-case", cost_cny="0.01", party_observation={})),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="对账"):
        ledger.accept(path)
    assert ledger == Ledger()


def test_development_review_cannot_open_validation_on_reflection_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from eval.evolve.stage_evolution import Example
    from eval.v3.business_suite import file_hash
    from scripts.devtools import rsi_sample_review as review

    loaded: list[str] = []

    def empty(split: str, ledger: review.Ledger) -> tuple[list[review.Row], list[Example]]:
        loaded.append(split)
        return [], []

    manifest = tmp_path / "registration.json"
    manifest.write_bytes(b"{}")
    monkeypatch.setattr(review, "DIRECTORY", tmp_path)
    monkeypatch.setattr(review, "REGISTRATION", file_hash(manifest))
    monkeypatch.setattr(review, "read_split", empty)
    with pytest.raises(ValueError, match="冻结记录"):
        review.review()
    assert loaded == ["reflection"]


def test_completed_sample_rejects_live_before_reading_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from scripts.live import rsi_sample

    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", budget.SAMPLE_BATCH)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(budget.SAMPLE_CAP))
    assert not budget.development_sample()
    assert budget.phase2_limits() == (budget.PHASE2_REVIEW_AT, budget.PHASE2_CNY_LIMIT)
    monkeypatch.setattr(sys, "argv", ["rsi_sample", "--live"])
    with pytest.raises(SystemExit, match="采集已结束"):
        rsi_sample.main()


def test_one_attempt_never_counts_as_formal_or_new_gain() -> None:
    import json

    from scripts.devtools.rsi_sample_review import EVIDENCE, FREEZE

    sample = json.loads((EVIDENCE / "rsi-development8.json").read_bytes())
    assert sample["freeze_sha256"] == FREEZE
    assert not sample["formal_trials"] and sample["blocks"]
    assert not sample["frozen_triggers"]
    rows = sample["reflection"] + sample["validation"]
    assert len({r["case"] for r in rows}) == 8
    assert all(r["verified"] == r["checks"] for r in rows)
    assert sum(r["resolved_by_builtin"] for r in rows) == 10
    assert all(not r["eligible_initial"] for r in sample["reflection"])
    assert sample["changes"] == {"reflection": [], "validation": []}
    assert sum(r["requests"] for r in rows) == sample["requests"] == 154
    assert sum(Decimal(r["cost_cny"]) for r in rows) == Decimal(sample["cost_cny"]) <= 2
