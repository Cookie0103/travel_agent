"""付费阶段用本机替身验证，绝不发模型请求。"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from backend.limits import Settings, deepseek_peak_at, price_for, settlement_price
from backend.providers.claude_agent.budget import Budget, Phase2ReviewRequired
from backend.providers.claude_agent.guard import Guard
from backend.providers.claude_agent.paid_eval import (
    PEAK_PAUSE,
    PROVIDER_PAUSE,
    PaidStage,
    active_paid_stage,
)
from eval.core.database import DatabaseEvaluation
from eval.v3.cases import V3Case, load_cases
from eval.v3.edit_observation import INTERACTION_VERSION
from eval.v3.run import BaselineDraftGate, TrialConfig, completed_keys, file_sha256, main, run_all
from eval.v3.score import SCORING_VERSION
from scripts.dev import main as dev_main
from tests.support.model_bodies import request_body


def test_beijing_peak_matches_price_and_prevents_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before_peak = datetime(2026, 11, 30, 0, 59, 59, tzinfo=UTC)
    peak = before_peak + timedelta(seconds=1)
    assert not deepseek_peak_at(before_peak) and deepseek_peak_at(peak)
    assert not deepseek_peak_at(datetime(2026, 11, 29, 1, tzinfo=UTC))
    assert not deepseek_peak_at(datetime(2026, 11, 30, 4, tzinfo=UTC))
    assert deepseek_peak_at(datetime(2026, 11, 30, 6, tzinfo=UTC))
    assert not deepseek_peak_at(datetime(2026, 11, 30, 10, tzinfo=UTC))
    assert settlement_price("deepseek-flash", peak) == price_for("deepseek-flash")
    assert settlement_price("deepseek-flash", before_peak) != price_for("deepseek-flash")

    policy = PaidStage("pilot", 11, tmp_path / "state.jsonl")
    assert policy.trial_start(before_peak) == PEAK_PAUSE
    assert policy.trial_start(peak) == PEAK_PAUSE
    assert policy.trial_start(peak + timedelta(hours=3)) is None

    # 真实 Budget 已预占后、转发前跨时段：没有 HTTP，也没有账本金额。
    clock = Mock()
    clock.now.side_effect = [before_peak - timedelta(minutes=5), peak]
    monkeypatch.setattr("backend.providers.claude_agent.guard.datetime", clock)
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    forward = Mock()
    guard = Guard(
        Settings("fixture", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        forward,
        paid_stage=policy,
    )
    assert guard.accept("/v1/messages", "Bearer " + guard.token, request_body())[0] == 400
    forward.assert_not_called()
    assert guard.http_requests == [] and policy.stopped() == PEAK_PAUSE
    assert budget.totals()[1] == Decimal(0)


def test_five_actual_auth_balance_errors_stop_across_guards_and_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Mock()
    clock.now.return_value = datetime(2026, 11, 29, 1, tzinfo=UTC)
    monkeypatch.setattr("backend.providers.claude_agent.guard.datetime", clock)
    path = tmp_path / "state.jsonl"
    statuses = [401, 402, 400, 401, 402, 403, 401, 402]
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    forward = Mock(side_effect=[(status, b"") for status in statuses])
    for _ in statuses:
        policy = PaidStage("pilot", 11, path)
        assert policy.stopped() is None
        guard = Guard(
            Settings("fixture", "deepseek-flash", Decimal(5), Decimal(0)),
            budget,
            forward,
            paid_stage=policy,
        )
        for _ in range(2):  # SDK 重发本地错误不会再碰供应商。
            assert guard.accept("/v1/messages", "Bearer " + guard.token, request_body())[0] == 400
        assert guard.attempts == 1
    next_stage = PaidStage("another", 12, path)
    assert next_stage.stopped() == "paid_provider_auth_or_balance_5"
    guard = Guard(
        Settings("fixture", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        forward,
        paid_stage=next_stage,
    )
    guard.accept("/v1/messages", "Bearer " + guard.token, request_body())
    assert forward.call_count == len(statuses)


def test_provider_recovery_requires_paused_state_and_preserves_paid_history(tmp_path: Path) -> None:
    path = tmp_path / "state.jsonl"
    policy = PaidStage("baseline", 61, path)
    policy.note_trial("run:complete:1", infra=False)
    policy.note_trial("run:unavailable:1", infra=True)
    with pytest.raises(ValueError, match="未达到"):
        policy.resume_after_provider_pause("run")

    for status in (401, 402, 403, 401, 402):
        policy.note_http(status)
    paused = PaidStage("baseline", 61, path)
    assert paused.stopped() == "paid_provider_auth_or_balance_5"
    previous_bytes = path.read_bytes()
    paused.resume_after_provider_pause("run")
    assert path.read_bytes().startswith(previous_bytes)
    marker = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert marker["resume_after_provider_pause"] == "run"
    assert (
        marker["auth_failures"] == 5 and marker["stage"] == "baseline" and marker["planned"] == 61
    )
    assert datetime.fromisoformat(marker["at_utc"]).utcoffset() == timedelta(0)

    resumed = PaidStage("baseline", 61, path)
    assert resumed.stopped() is None
    assert resumed.completed == {"run:complete:1", "run:unavailable:1"}
    assert resumed.failed == {"run:unavailable:1"}
    assert PaidStage("another-stage", 60, path).stopped() is None
    for _ in range(4):
        resumed.note_http(402)
        assert resumed.stopped() is None
    resumed.note_http(402)
    assert PaidStage("baseline", 61, path).stopped() == "paid_provider_auth_or_balance_5"


def test_provider_recovery_does_not_clear_independent_infra_limit(tmp_path: Path) -> None:
    path = tmp_path / "state.jsonl"
    policy = PaidStage("baseline", 61, path)
    for i in range(3):
        policy.note_trial(f"run:unavailable-{i}:1", infra=True)
    for _ in range(5):
        policy.note_http(403)
    policy.resume_after_provider_pause("run")

    assert policy.stopped() == "paid_infra_limit:3/3"
    assert PaidStage("baseline", 61, path).stopped() == "paid_infra_limit:3/3"


def test_provider_interruption_does_not_count_as_completed_or_baseline_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = PaidStage("baseline", 61, tmp_path / "state.jsonl")
    for _ in range(4):
        policy.note_http(402)
    clock = Mock()
    clock.now.return_value = datetime(2026, 11, 29, 1, tzinfo=UTC)
    monkeypatch.setattr("eval.v3.run.datetime", clock)
    case = Mock(
        spec=V3Case, case_id="pending", requires_draft=True, category="main_flow", fault=None
    )

    async def interrupted(*args: object) -> dict[str, object]:
        policy.note_http(402)
        return {
            "case_id": "pending",
            "trial": 1,
            "draft_exists": True,
            "success": False,
            "infra_error": "provider_error",
        }

    monkeypatch.setattr("eval.v3.run.run_trial", interrupted)
    monkeypatch.setattr("eval.v3.run.finish_trial", Mock())
    gate = BaselineDraftGate()
    config = TrialConfig(
        False,
        False,
        tmp_path,
        {"run_name": "run", "profile": "offline", "git_sha": "test", "trial_group": "test"},
        paid_stage=policy,
        baseline_draft_gate=gate,
    )
    rows: list[dict[str, object]] = []
    assert (
        asyncio.run(
            run_all(
                Mock(spec=DatabaseEvaluation), [case], 1, config, max_cny=None, on_row=rows.append
            )
        )
        == PROVIDER_PAUSE
    )
    assert rows[0]["infra_error"] == PROVIDER_PAUSE and rows[0]["cost_cny"] == "0"
    assert gate.completed == 0 and policy.completed == set()
    assert completed_keys(rows, 1, paid_stage=True) == set()


@pytest.mark.parametrize(("legacy", "blind"), [(False, False), (True, False), (False, True)])
def test_provider_resume_cli_checks_original_run_and_skips_historical_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool, blind: bool
) -> None:
    names = ["done", "affected", "pending"]
    cases = tmp_path / ("holdout.jsonl" if blind else "cases.jsonl")
    cases.write_text(
        "\n".join(
            json.dumps(
                {
                    "case_id": name,
                    "category": "main_flow",
                    "title": name,
                    "user_script": [{"say": "你好"}],
                    "rubric": [{"id": f"r{i}", "q": "q"} for i in range(3)],
                }
            )
            for name in names
        ),
        encoding="utf-8",
    )
    directory = tmp_path / "run"
    directory.mkdir()
    state = tmp_path / "state.jsonl"
    policy = PaidStage("baseline", 3, state)
    policy.note_trial("run:done:1", infra=False)
    if legacy:
        policy.note_trial("run:affected:1", infra=True)
    for _ in range(5):
        policy.note_http(402)
    before = state.read_bytes()
    (directory / "trials.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "case_id": name,
                    "scoring_version": SCORING_VERSION,
                    "interaction_version": INTERACTION_VERSION,
                    "trial": 1,
                    "paid_stage": "baseline",
                    "infra_error": infra,
                }
            )
            for name, infra in (
                ("done", None),
                ("affected", "provider_error" if legacy else PROVIDER_PAUSE),
            )
        )
        + "\n",
        encoding="utf-8",
    )
    case_digest = file_sha256(cases)
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "run_name": "run",
                "scoring_version": SCORING_VERSION,
                "interaction_version": INTERACTION_VERSION,
                "live": True,
                "repeat": 1,
                "profile": "human",
                "cases": names,
                "cases_sha256": case_digest,
                "case_split": "holdout" if blind else None,
                "skills": {},
                "paid_stage": "baseline",
                "paid_stage_trials": 3,
                "paid_state": str(state),
                "stopped": PROVIDER_PAUSE,
            }
        ),
        encoding="utf-8",
    )
    if blind:
        fixture_cases = load_cases(cases)
        monkeypatch.setattr(
            "eval.v3.run.holdout_cases", Mock(return_value=(fixture_cases, case_digest))
        )
        # 留出续跑使用已核验的同一份哈希，不再打开输入。
        monkeypatch.setattr("eval.v3.run.file_sha256", Mock(side_effect=AssertionError("二次读取")))
    monkeypatch.setattr("eval.v3.run.refuse_live_under_pytest", Mock())
    monkeypatch.setattr("eval.v3.run.configure_profile", Mock())
    monkeypatch.setattr("scripts.dev.configure_environment", Mock())
    monkeypatch.setattr("dotenv.load_dotenv", Mock())
    monkeypatch.setenv("LLM_PROVIDER", "fixture")
    monkeypatch.setattr(
        "backend.providers.claude_agent.settings.load_runtime_settings",
        Mock(return_value=Settings("fixture", "deepseek-flash", Decimal(5), Decimal(0))),
    )
    budget = Mock()
    monkeypatch.setattr(
        "backend.providers.claude_agent.live.runtime_budget", Mock(return_value=budget)
    )
    monkeypatch.setattr("eval.v3.run._database_url", Mock())
    url = Mock()
    url.render_as_string.return_value = "postgresql://u:p@127.0.0.1/travel_agent_eval_" + "b" * 32
    monkeypatch.setattr("eval.v3.run.temporary_database", Mock(return_value=nullcontext(url)))
    monkeypatch.setattr("eval.v3.run.signal.signal", Mock())
    workspaces: list[Path] = []

    async def record_blind_row(
        *args: object, on_row: Callable[[dict[str, object]], None], **_kwargs: object
    ) -> None:
        config = args[3]
        assert isinstance(config, TrialConfig) and config.private_workspace is not None
        workspaces.append(config.private_workspace)
        assert config.private_workspace.exists()
        on_row(
            {
                "case_id": "affected",
                "category": "main_flow",
                "scoring_version": SCORING_VERSION,
                "interaction_version": INTERACTION_VERSION,
                "trial": 1,
                "success": False,
                "first_pass": False,
                "infra_error": None,
                "paid_stage": "baseline",
                "checks": [{"id": "draft", "outcome": "fail", "detail": "自制私有详情"}],
                "turns": [{"user": "自制私有详情"}],
            }
        )

    run = AsyncMock(return_value=None, side_effect=record_blind_row if blind else None)
    monkeypatch.setattr("eval.v3.run.run_all", run)
    monkeypatch.setattr("eval.v3.run.write_reports", Mock())

    @asynccontextmanager
    async def fake_db(url: object) -> AsyncIterator[DatabaseEvaluation]:
        yield Mock(spec=DatabaseEvaluation)

    monkeypatch.setattr("eval.v3.run.database_evaluation", fake_db)
    args = [
        "--live",
        "--holdout" if blind else "--cases",
        str(cases),
        "--resume",
        str(directory),
        "--paid-stage",
        "baseline:3",
        "--paid-state",
        str(state),
    ]
    flag = "--resume-after-provider-pause"
    assert main(args) == 1
    assert main([*args, flag, "--profile", "relaxed"]) == 2
    other_state = tmp_path / "other-state.jsonl"
    other_state.write_bytes(before)
    assert main([*args, flag, "--paid-state", str(other_state)]) == 2
    assert other_state.read_bytes() == before
    budget.check_authorization.side_effect = Phase2ReviewRequired(Decimal(210))
    assert main([*args, flag]) == 1
    assert state.read_bytes() == before
    run.assert_not_awaited()

    budget.check_authorization.side_effect = None
    assert main([*args, flag]) == 0
    assert PaidStage("baseline", 3, state).stopped() is None
    assert state.read_bytes().startswith(before)
    assert run.await_args is not None
    expected = {("done", 1), ("affected", 1)} if legacy else {("done", 1)}
    assert run.await_args.kwargs["skip"] == expected
    if blind:
        assert len(workspaces) == 1 and not workspaces[0].exists()
        saved = (directory / "trials.jsonl").read_text(encoding="utf-8")
        assert "自制私有详情" not in saved
        assert json.loads(saved.splitlines()[-1])["failed_check_ids"] == ["draft"]


def test_dev_forwards_explicit_provider_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    command = Mock(return_value=0)
    monkeypatch.setattr("scripts.dev.run_command", command)
    monkeypatch.setattr("scripts.dev.configure_environment", Mock())
    assert dev_main(["eval-v3", "--live", "--resume", "run", "--resume-after-provider-pause"]) == 0
    assert "--resume-after-provider-pause" in command.call_args.args[0]


def test_infra_threshold_and_peak_only_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.jsonl"
    policy = PaidStage("validation", 50, path)
    for index in range(27):
        policy.note_trial(f"previous-version:solved:{index}", infra=False)
    for index in range(3):
        policy.note_trial(f"previous-version:failed:{index}", infra=True)
    assert policy.stopped() is None
    resumed = PaidStage("validation", 50, path)
    resumed.note_trial("previous-version:failed:0", infra=True)
    assert resumed.stopped() is None

    clock = Mock()
    clock.now.return_value = datetime(2026, 11, 29, 1, tzinfo=UTC)
    monkeypatch.setattr("eval.v3.run.datetime", clock)
    seen: list[str] = []

    async def failed_case(
        business: DatabaseEvaluation,
        case: V3Case,
        repeat: int,
        config: TrialConfig,
        trace_id: str,
    ) -> dict[str, object]:
        assert await asyncio.to_thread(active_paid_stage.get) is resumed
        seen.append(case.case_id)
        return {"success": False, "infra_error": "harness:ValueError"}

    monkeypatch.setattr("eval.v3.run.run_trial", failed_case)
    monkeypatch.setattr("eval.v3.run.finish_trial", Mock())
    cases: list[V3Case] = [
        Mock(spec=V3Case, case_id=key, category="main_flow", fault=None) for key in ("a", "b")
    ]
    rows: list[dict[str, object]] = []
    config = TrialConfig(
        False,
        False,
        tmp_path,
        {
            "run_name": "second-version",
            "profile": "offline",
            "git_sha": "test",
            "trial_group": "test",
        },
        paid_stage=resumed,
    )
    result = asyncio.run(
        run_all(Mock(spec=DatabaseEvaluation), cases, 1, config, max_cny=None, on_row=rows.append)
    )
    assert result == "paid_infra_limit:4/31"
    assert seen == ["a"] and len(rows) == 1 and rows[0]["paid_stage"] == "validation"
    assert PaidStage("validation", 50, path).stopped() == result
    assert PaidStage("baseline", 1, path).stopped() is None
    saved = [
        {"case_id": "infra", "trial": 1, "infra_error": "timeout"},
        {"case_id": "partial", "trial": 1, "infra_error": PEAK_PAUSE},
        {"case_id": "business_failure", "trial": 1, "success": False},
    ]
    assert completed_keys(saved, 1) == {("business_failure", 1)}
    assert completed_keys(saved, 1, paid_stage=True) == {("infra", 1), ("business_failure", 1)}

    # 即使这就是最后一题，210 元先于设施阈值，且试验结果已经落盘。
    limit = PaidStage("other", 1, path)
    limit_config = TrialConfig(False, False, tmp_path, config.meta, paid_stage=limit)
    budget = Mock()
    budget.totals.return_value = 1, Decimal(210)
    limit_config.budget = budget
    limit_rows: list[dict[str, object]] = []

    async def reaches_limit(
        business: DatabaseEvaluation,
        case: V3Case,
        repeat: int,
        config: TrialConfig,
        trace_id: str,
    ) -> dict[str, object]:
        budget.check_authorization.side_effect = Phase2ReviewRequired(Decimal(210))
        return {"success": False, "infra_error": "provider_error"}

    monkeypatch.setattr("eval.v3.run.run_trial", reaches_limit)
    assert (
        asyncio.run(
            run_all(
                Mock(spec=DatabaseEvaluation),
                [cases[0]],
                1,
                limit_config,
                max_cny=None,
                on_row=limit_rows.append,
            )
        )
        == "phase2_review:210"
    )
    assert len(limit_rows) == 1 and limit.stopped() is None
