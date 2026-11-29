"""付费阶段用本机替身验证，绝不发模型请求。"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.limits import Settings, deepseek_peak_at, price_for, settlement_price
from backend.providers.claude_agent.budget import Budget, Phase2ReviewRequired
from backend.providers.claude_agent.guard import Guard
from backend.providers.claude_agent.paid_eval import PEAK_PAUSE, PaidStage, active_paid_stage
from eval.core.database import DatabaseEvaluation
from eval.v3.cases import V3Case
from eval.v3.run import TrialConfig, completed_keys, run_all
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

    # 即使这就是最后一题，70 元先于设施阈值，且试验结果已经落盘。
    limit = PaidStage("other", 1, path)
    limit_config = TrialConfig(False, False, tmp_path, config.meta, paid_stage=limit)
    budget = Mock()
    budget.totals.return_value = 1, Decimal(70)
    limit_config.budget = budget
    limit_rows: list[dict[str, object]] = []

    async def reaches_limit(
        business: DatabaseEvaluation,
        case: V3Case,
        repeat: int,
        config: TrialConfig,
        trace_id: str,
    ) -> dict[str, object]:
        budget.check_authorization.side_effect = Phase2ReviewRequired(Decimal(70))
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
        == "phase2_review:70"
    )
    assert len(limit_rows) == 1 and limit.stopped() is None
