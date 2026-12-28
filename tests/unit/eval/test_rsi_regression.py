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
    with pytest.raises(ValueError, match="冻结登记"):
        registration(tasks[::-1], skills)
    with pytest.raises(ValueError, match="冻结登记"):
        registration(tasks, skills.model_copy(update={"repair_intent": False}))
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

    from scripts.devtools.rsi_regression_review import ARCHIVE, archive, everyday, summarize

    saved = archive()
    reviewed = saved["aggregate"]
    assert saved["blocks"] == ["known_cases_only", "paid_batch_closed"]
    assert Decimal(saved["accounting"]["cost_cny"]) <= 6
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


def test_latest_compares_one_pair_and_separates_thresholds() -> None:
    from eval.evolve.policy import policy
    from scripts.devtools.rsi_regression_review import latest

    result = latest()
    assert result["version"] == "P-365" and result["original"] == "373df69"
    assert result["versions"] == policy().versions()
    assert result["minimum"]["covered"] == 10
    assert result["joint_requirements"] == {"success": 26, "covered": 10, "stable": 8}
    assert result["minimum_extra_successes"] == 2
    assert not result["meets_rates"]
    assert "stability_floor" in result["blocks"]
    for name, counts, timing in [
        ("before", (19, 7, 6, 3), (147, 7.393, 52.628, 29.702, 216.981)),
        ("after", (26, 11, 6, 4), (140, 7.854, 32.768, 26.593, 147.258)),
    ]:
        arm = result[name]
        passed, covered, stable, regular = counts
        assert arm["sessions"] == 36 and arm["journeys"] == 12
        assert arm["success"] == passed and arm["pass_at_1"] == passed / 36
        assert arm["covered"] == covered and arm["pass_at_3"] == covered / 12
        assert arm["stable"] == stable and arm["pass_power_3"] == stable / 12
        assert arm["regular_subset"]["stable"] == regular
        assert arm["regular_subset"]["journeys"] == 6
        assert arm["regular_subset"]["post_hoc"] is True
        turn, session = arm["turn_s"], arm["session_s"]
        assert session["measured_n"] == 36
        assert (
            turn["measured_n"],
            turn["p50"],
            turn["p95"],
            session["p50"],
            session["p95"],
        ) == timing
    assert result["after"]["strict_success"] == 21


def test_timings_require_every_matched_session_once() -> None:
    import json

    from scripts.devtools.rsi_regression_review import TIMINGS, latency

    items = json.loads(TIMINGS.read_bytes())
    for broken in (
        items[:-1],
        [items[1], *items[1:]],
        [dict(items[0], repeat=True), *items[1:]],
        [dict(items[0], turn_s=[float("nan")]), *items[1:]],
        [dict(items[0], turn_s=[]), *items[1:]],
        [dict(items[0], turn_s=[-1]), *items[1:]],
        [dict(items[0], turn_s=[True]), *items[1:]],
    ):
        with pytest.raises(ValueError):
            latency(broken)


def test_default_and_known_regression_show_the_same_closed_batch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import runpy
    import sys

    reports = []
    for flags in ([], ["--known-regression"]):
        monkeypatch.setattr(sys, "argv", ["rsi_preflight", *flags])
        with pytest.raises(SystemExit) as stopped:
            runpy.run_path("scripts/devtools/rsi_preflight.py", run_name="__main__")
        assert stopped.value.code == 1
        reports.append(json.loads(capsys.readouterr().out))
    assert reports[0] == reports[1]
    assert reports[0]["version"] == "P-365"
    assert reports[0]["after"]["covered"] == 11
    assert "paid_batch_closed" in reports[0]["blocks"]


def test_frozen_recipe_does_not_fit_or_accept_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from eval.evolve import policy as frozen
    from eval.evolve import visit_search
    from eval.evolve.policy_search import rebuild
    from scripts.devtools.rsi_regression_review import latest

    reconstructed = rebuild()

    def forbidden() -> None:
        raise AssertionError("读取冻结版本不应搜索候选")

    monkeypatch.setattr(visit_search, "learn", forbidden)
    assert frozen.policy() == reconstructed
    drift = tmp_path / "policy.json"
    drift.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(frozen, "RECIPE", drift)
    with pytest.raises(ValueError, match="冻结"):
        frozen.policy()

    with pytest.raises(ValueError, match="冻结"):
        latest()


def test_replay_rejects_different_skill_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from backend.tools import skill_config
    from scripts.devtools.rsi_regression_review import latest

    monkeypatch.setattr(skill_config, "BUILTIN_SKILLS", tmp_path)
    (tmp_path / "budget-scope.md").write_text("changed instructions", encoding="utf-8")
    with pytest.raises(ValueError, match="Skill 正文"):
        latest()


def test_private_replay_on_a_fresh_checkout_is_not_a_failed_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from scripts.devtools import rsi_preflight, rsi_regression_review

    monkeypatch.setattr(rsi_regression_review, "DIRECTORY", tmp_path)
    monkeypatch.setattr(sys, "argv", ["rsi_preflight", "--verify-local"])
    with pytest.raises(SystemExit) as error:
        rsi_preflight.main()
    output = capsys.readouterr()
    assert error.value.code == 2 and not output.out
    assert "原始回执" in output.err and "--verify-local" in output.err
    assert str(tmp_path) not in output.err


def test_skill_loads_are_distinct_from_sessions_and_policy_flags() -> None:
    import hashlib

    from backend.tools.contracts import with_repair_rounds
    from scripts.devtools.rsi_regression_review import latest, skill_usage

    loads = latest()["skill_usage"]
    assert len(loads) == 16 and sum(d["loads"] for d in loads.values()) == 200
    assert loads["day-planning"]["sessions"] == 16 and loads["day-planning"]["loads"] == 20
    assert "lookup" not in loads
    skills = policy()
    for name, item in loads.items():
        rendered = with_repair_rounds(skills.path(name).read_text(encoding="utf-8"), None)
        assert item["sha256"] == hashlib.sha256(rendered.encode()).hexdigest()
    item = dict(name="day-planning", sha256="a" * 64)
    assert skill_usage([dict(skills=[item, item]), dict(skills=[])]) == {
        "day-planning": dict(loads=2, sessions=1, sha256="a" * 64)
    }
    with pytest.raises(ValueError, match="版本"):
        skill_usage([dict(skills=[item]), dict(skills=[dict(item, sha256="b" * 64)])])


def test_current_drafts_across_every_required_journey() -> None:
    """复核事后体验诊断。只计既有 current-draft 检查，不改整场通过条件。"""
    from eval.v3.cases import CurrentDraftCheck
    from scripts.devtools.rsi_outcomes import _source
    from scripts.devtools.rsi_regression_review import archive

    required = {c.case_id for c, _ in schedule() if c.requires_draft}
    checked = {
        c.case_id
        for c, _ in schedule()
        if any(
            isinstance(item, CurrentDraftCheck) and item.id == "current-draft"
            for item in c.hard_checks
        )
    }
    assert required == checked and len(required) == 8
    before = [t for t in _source()["trials"] if t["arm"] == "legacy"]
    after = archive()["trials"]
    for records, total, stable in ((before, 17, 4), (after, 23, 7)):
        rows = [r for r in records if r["case_id"] in required]
        assert len(rows) == 24
        assert {(r["case_id"], r["repeat"]) for r in rows} == {
            (cid, i) for cid in required for i in (1, 2, 3)
        }
        wins = {
            cid: sum("current-draft" not in r["failed_checks"] for r in rows if r["case_id"] == cid)
            for cid in required
        }
        assert sum(wins.values()) == total
        assert sum(n == 3 for n in wins.values()) == stable


def test_local_search_diagnostic_never_changes_the_scores() -> None:
    from scripts.devtools.rsi_regression_review import latest

    report = latest(diagnose=True)
    diagnostic = report.pop("diagnosis")
    assert report == latest()
    assert diagnostic["visits"]["trials"] == 251
    assert diagnostic["visits"]["budgets"]["5"]["stop"] == "budget"
    assert diagnostic["visits"]["budgets"]["5"]["retained"] == 243
    assert diagnostic["visits"]["budgets"]["6"]["retained"] == 251
    assert diagnostic["visits"]["budgets"]["10"] == diagnostic["visits"]["budgets"]["20"]
    assert diagnostic["party"]["validation"]["existing_gains"] == 0
    gaps = diagnostic["remaining"]["two_of_three"]
    assert set(gaps) == {"biz-hotel-019", "biz-edit-013", "biz-weather-011"}
    assert gaps["biz-hotel-019"]["checks"] == ["budget-unit"]
    assert "current-draft" in gaps["biz-weather-011"]["checks"]
    assert diagnostic["remaining"]["only_age_failures"] == []


def test_interview_figures_follow_the_published_records() -> None:
    """主表每一列都要对应同一批次。常规场景严格使用单列的事后子集。"""
    from scripts.devtools.rsi_regression_review import ARCHIVE, latest

    guide = ARCHIVE.parents[2] / "final-results.md"
    cells = {}
    for line in guide.read_text(encoding="utf-8").splitlines():
        if line.startswith("| "):
            fields = [part.strip().strip("*") for part in line.strip("|").split("|")]
            cells[fields[0]] = fields[1:3]
    report = latest()
    for column, version in enumerate(("before", "after")):
        arm = report[version]
        assert cells["pass@1"][column] == f"{arm['pass_at_1']:.2%}"
        assert cells["pass@3"][column] == f"{arm['pass_at_3']:.2%}"
        regular = arm["regular_subset"]
        assert cells["pass^3（常规场景）"][column] == f"{regular['pass_power_3']:.2%}"
        for label, key in (("单轮", "turn_s"), ("Session", "session_s")):
            for percentile in ("p50", "p95"):
                assert (
                    cells[f"{label} {percentile.upper()}"][column]
                    == f"{arm[key][percentile]:.2f} s"
                )
