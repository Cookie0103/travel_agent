"""用真实出站守卫和本地回执验证评测缓存的身份边界。"""

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.limits import Settings
from backend.providers.claude_agent import live
from backend.providers.claude_agent.budget import Budget
from backend.providers.claude_agent.guard import Guard
from eval.core.evaluation_world import phase2_world
from tests.support.model_bodies import request_body, response_body


def test_cache_scope_follows_eval_user_and_session_not_cli_or_turn(tmp_path: Path) -> None:
    sent: list[bytes] = []
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))

    def capture(body: bytes) -> tuple[int, bytes]:
        sent.append(body)
        return 200, response_body()

    def send(context: RunContext | None, cli_id: str) -> str:
        guard = Guard(
            Settings("offline", "deepseek-flash", Decimal(5), Decimal(0)), budget, capture
        )
        guard.cache_context = context
        body = request_body(metadata={"user_id": cli_id})
        status, _ = guard.accept("/v1/messages", "Bearer " + guard.token, body)
        assert status == 200
        outbound = json.loads(sent[-1])
        assert outbound["messages"] == json.loads(body)["messages"]
        assert outbound["tools"] == json.loads(body)["tools"]
        key = outbound["metadata"]["user_id"]
        assert isinstance(key, str) and key and key not in repr(guard)
        return key

    session = RunContext(uuid4())
    first = send(session, "cli-a")
    assert first == send(replace(session, run_id=uuid4()), "cli-b")
    assert first != send(replace(session, user_id=uuid4()), "cli-a")
    assert first != send(replace(session, session_id=uuid4()), "cli-a")
    assert send(None, "cli-a") == "cli-a"
    assert session.user_id.hex not in first.replace("-", "")
    assert session.session_id.hex not in first.replace("-", "")
    assert budget.totals()[0] == 5


def test_malformed_cache_metadata_never_reaches_provider_or_budget(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    guard = Guard(
        Settings("offline", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: (200, response_body()),
    )
    guard.cache_context = RunContext(uuid4())
    status, _ = guard.accept("/v1/messages", "Bearer " + guard.token, request_body(metadata=[]))
    assert status == 400 and not guard.attempts and budget.totals()[0] == 0


@pytest.mark.parametrize("suite", ["v3", "probe"])
def test_only_v3_fixture_runs_replace_sdk_identity(
    suite: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = RunContext(uuid4())
    requests: list[bytes] = []

    def capture(body: bytes) -> tuple[int, bytes]:
        requests.append(body)
        return 200, response_body()

    class Sent(Exception):
        pass

    def intercept(guard: Guard) -> None:
        guard.forward = capture
        body = request_body(
            tools=[{"name": name} for name in sorted(guard.allowed_tools)],
            metadata={"user_id": "cli-id"},
        )
        assert guard.accept("/v1/messages", "Bearer " + guard.token, body)[0] == 200
        raise Sent

    monkeypatch.setattr(live, "serve", intercept)
    monkeypatch.setattr(live, "find_cli", lambda env: tmp_path / "offline")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DAILY_BUDGET_CNY", "10")
    with pytest.raises(Sent):
        live.run_live(
            "测试",
            context,
            tmp_path,
            database_dsn="postgresql://localhost/travel_agent_eval_" + "0" * 32,
            provider="deepseek",
            evaluation={"suite": suite},
            evaluation_world=phase2_world(),
            evaluation_fault="phase2-world",
        )
    assert (json.loads(requests[0])["metadata"]["user_id"] != "cli-id") == (suite == "v3")
