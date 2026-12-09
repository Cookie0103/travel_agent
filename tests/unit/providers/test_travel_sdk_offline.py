"""R01/R02：真实 SDK/CLI 调用旅行查询与地区 Wiki 工具并续接；全部 API 响应来自本地脚本。"""

import os
from decimal import Decimal
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest

from backend.limits import Provider, Settings
from backend.mcp.bridge import sdk_tool_name
from backend.providers.claude_agent.budget import LIMITS, Budget
from backend.providers.claude_agent.environment import find_cli, worker_environment
from backend.providers.claude_agent.guard import Guard, serve
from backend.providers.claude_agent.process import invoke_worker, run_process
from tests.support.cli import requires_claude_cli
from tests.unit.providers.test_sdk_cli_offline import scripted_response


@requires_claude_cli
@pytest.mark.parametrize(
    "provider,model",
    [
        ("deepseek", "deepseek-flash"),
        ("anthropic", "claude-haiku-4-5-20251001"),
        ("anthropic", "claude-haiku-5-5"),
    ],
)
def test_sdk_executes_travel_tools_and_resumes_same_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: Provider, model: str
) -> None:
    root = Path(__file__).resolve().parents[3]
    calls: tuple[tuple[str, dict[str, object]], ...] = (
        (sdk_tool_name("search_places"), {"city": "京都", "query": "室内", "limit": 2}),
        (sdk_tool_name("search_content"), {"city": "京都", "query": "室内", "limit": 2}),
        (sdk_tool_name("search_region_cities"), {"region": "日本的东北地区"}),
    )
    settings = Settings("offline-token", model, Decimal(5), Decimal(5), provider)
    if provider == "anthropic":
        # 仅给本地脚本传输授予合成额度；测试结束恢复，绝不修改真实美元授权。
        monkeypatch.setitem(LIMITS, "USD", (Decimal(5), 100))
    guard = Guard(
        settings,
        Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5), settings.currency),
        partial(scripted_response, tool_calls=calls),
        allowed_tools=frozenset(name for name, _ in calls),
    )
    with serve(guard) as endpoint:
        directory = tmp_path / "worker"
        cli = find_cli(os.environ)
        env = worker_environment(os.environ, directory, root, endpoint, guard.token, model)
        version = run_process([str(cli), "--version"], directory, env, timeout=10)
        report = invoke_worker(
            cli,
            directory,
            env,
            module="backend.providers.claude_agent.worker",
            payload={
                "prompts": ["京都室内景点", "请复述已有结果"],
                "user_id": str(uuid4()),
                "session_id": str(uuid4()),
                "cli_version": version.stdout.split()[0],
                "provider": provider,
            },
        )
    assert report["status"] == "success", (report, guard.failures)
    results, events = report["results"], report["events"]
    assert isinstance(results, list) and len(results) == 2
    assert results[0]["reference"]["sdk_session_id"] == results[1]["reference"]["sdk_session_id"]
    assert "fixture:kyoto-v1" in results[0]["outcome"]["text"]
    assert "fixture:kyoto-guide-v1" in results[0]["outcome"]["text"]
    assert "tohoku/miyagi/sendai-area/" in results[0]["outcome"]["text"]
    assert isinstance(events, list)
    assert {e["tool_name"] for e in events if e["kind"] == "tool_finished"} == {
        "search_places",
        "search_content",
        "search_region_cities",
    }
    assert guard.attempts == 3 and not guard.failures
    identity = report["identity"]
    assert isinstance(identity, dict) and (identity["provider"], identity["model"]) == (
        provider,
        model,
    )
    assert all(o["currency"] == settings.currency for o in guard.observations)
