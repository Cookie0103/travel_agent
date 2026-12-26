"""普通用户轮次可以超过开发档位的总次数。只替换数据库读和模型，不访问供应商。"""

from pathlib import Path
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.travel_request import TravelRequest
from backend.providers.claude_agent import worker
from backend.providers.claude_agent.database_tools import DatabaseTools
from backend.services.travel import TravelService


@pytest.mark.parametrize(("profile", "cap"), [("default", 16), ("relaxed", 40)])
@pytest.mark.asyncio
async def test_user_and_automation_tool_limits(
    profile: str, cap: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRAVEL_PROFILE", profile)
    monkeypatch.setenv("ANTHROPIC_MODEL", "offline")

    async def snapshot(*args: object, **kwargs: object) -> tuple[str, int, int]:
        return "", 0, 0

    async def request(*args: object) -> TravelRequest:
        return TravelRequest()

    async def run_prompts(
        prompts: object,
        context: RunContext,
        identity: object,
        cli: Path,
        definitions: object,
        executor: DatabaseTools,
        system: str,
        **kwargs: object,
    ) -> dict[str, object]:
        for _ in range(limit):
            result = await executor.execute(context, "load_skill", {"name": "hotel-comparison"})
            assert result.code is None
        last = await executor.execute(context, "load_skill", {"name": "hotel-comparison"})
        return {"error": last.code, "detail": last.detail}

    monkeypatch.setattr(DatabaseTools, "context_snapshot", snapshot)
    monkeypatch.setattr(TravelService, "read_request", request)
    monkeypatch.setattr(worker, "run_prompts", run_prompts)
    payload: dict[str, object] = {
        "prompts": ["东京三日游"],
        "user_id": str(uuid4()),
        "session_id": str(uuid4()),
        "cli_version": "offline",
        "database_dsn": "postgresql+psycopg://localhost/offline",
    }
    limit = 256
    user = await worker.run({**payload, "limit_tool_calls": False}, tmp_path)
    assert user["error"] is None
    evaluation = await worker.run({**payload, "v3_skill_evaluation": True}, tmp_path)
    assert evaluation == {"error": "blocked", "detail": ("tool_call_cap",)}
    limit = cap
    development = await worker.run(payload, tmp_path)
    assert development == {"error": "blocked", "detail": ("tool_call_cap",)}


@pytest.mark.parametrize("profile", ["default", "relaxed", "human"])
def test_planning_limits_support_two_week_itinerary(
    profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.profile import current, planning_limits

    monkeypatch.setenv("TRAVEL_PROFILE", profile)
    for automated in (True, False):
        limits = planning_limits(automated=automated)
        assert limits.max_calls == (256 if automated else None)
        assert limits.max_turns is None and limits.max_validations is None
        assert limits.max_attempts is not None and limits.max_attempts > 256
        assert limits.daily_defaults == current().daily_defaults
        assert limits.run_timeout == current().run_timeout
        assert all(cap is None for cap in limits.run_caps.values())


@pytest.mark.asyncio
async def test_receipt_only_keeps_parent_allowlist_and_blocks_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.providers.claude_agent.evaluation import evaluation_definitions
    from backend.tools.contracts import ToolDefinition
    from scripts.live.triangle import followup_policy

    monkeypatch.setenv("ANTHROPIC_MODEL", "offline")
    policy = followup_policy()

    async def snapshot(
        self: DatabaseTools, context: RunContext, **kwargs: object
    ) -> tuple[str, int, int]:
        self.receipt_run = context
        return "", 3, 0

    async def run_prompts(
        prompts: object,
        context: RunContext,
        identity: object,
        cli: Path,
        definitions: tuple[ToolDefinition, ...],
        executor: DatabaseTools,
        system: str,
        **kwargs: object,
    ) -> dict[str, object]:
        parent = evaluation_definitions("full", database=True)
        assert {tool.name for tool in definitions} == {tool.name for tool in parent}
        for name in ("stage_plan_change", "update_conversation_state", "search_hotel_offers"):
            result = await executor.execute(context, name, {})
            assert result.code == "blocked" and result.detail == ("receipt_only",)
        assert await executor.continuation_reason(context, 1) is None
        return {"status": "ok"}

    monkeypatch.setattr(DatabaseTools, "context_snapshot", snapshot)
    monkeypatch.setattr(worker, "run_prompts", run_prompts)
    payload: dict[str, object] = {
        "prompts": ["我们选好了"],
        "user_id": str(uuid4()),
        "session_id": str(uuid4()),
        "cli_version": "offline",
        "skill_config": policy.model_dump(mode="json"),
        "v3_skill_evaluation": True,
        "database_dsn": "postgresql+psycopg://127.0.0.1/travel_agent_eval_" + "a" * 32,
    }
    assert await worker.run(payload, tmp_path) == {"status": "ok"}
