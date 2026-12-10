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
        for _ in range(cap):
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
    user = await worker.run({**payload, "limit_tool_calls": False}, tmp_path)
    assert user["error"] is None
    development = await worker.run(payload, tmp_path)
    assert development == {"error": "blocked", "detail": ("tool_call_cap",)}
