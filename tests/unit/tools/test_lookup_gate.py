"""隔离执行器的相邻性、额度和缓存回退，不请求外部服务。"""

from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.adapters.external_api import ApiUsage
from backend.adapters.google_maps import GoogleMaps
from backend.adapters.live_data import LiveData
from backend.domain.execution import RunContext
from backend.domain.external_data import ExternalAttempt
from backend.tools.contracts import ToolResult
from backend.tools.lookup_program import LookupGate, LookupProgram

NAME = "search_places"
ARGS: dict[str, object] = {"city": "京都", "query": "无覆盖的地点"}
EMPTY = ToolResult(
    {"places": []},
    data_mode="snapshot",
    empty=True,
    model_data={"places": [], "recovery": {"op": "report_gap"}},
    external=ExternalAttempt(kind="quota_exhausted", cap_scope="daily", used=0, limit=0),
)


@pytest.fixture
def live() -> LiveData:
    usage = ApiUsage(Mock(), {"GOOGLE_PLACES_DAILY_CAP": "0"})
    return LiveData(GoogleMaps("", Mock(), usage), None, usage, Mock(), {})


def prime(ctx: RunContext, live: LiveData) -> LookupGate:
    gate = LookupGate(LookupProgram("probe", "repeat"))
    assert gate.before(ctx, NAME, ARGS, live, lambda _: False) is None
    gate.after(ctx, NAME, ARGS, EMPTY)
    return gate


def test_same_run_retries_never_renew_the_snapshot_lease(
    live: LiveData, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Mock(return_value=1.0)
    monkeypatch.setattr("backend.tools.lookup_program.monotonic", clock)
    ctx = RunContext(uuid4())
    gate = prime(ctx, live)
    for index in range(1, 4):
        clock.return_value += 19
        retry = ARGS | {"query": f"无覆盖的地点{index}"}
        result = gate.before(ctx, NAME, retry, live, lambda _: False)
        assert result and result.detail == ("repeat_blocked", "quota_empty_skipped")
        gate.after(ctx, NAME, retry, result)
    clock.return_value = 61
    assert gate.before(ctx, NAME, ARGS, live, lambda _: False) is None


def test_live_quota_must_be_specific_to_places_and_still_valid(live: LiveData) -> None:
    ctx = RunContext(uuid4())
    live.usage.daily["places"] = 10
    live.usage._denied["geocode"] = (datetime.now(UTC).date(), 10, monotonic() + 50)
    assert prime(ctx, live).before(ctx, NAME, ARGS, live, lambda _: False) is None
    live.usage._denied["places"] = live.usage._denied["geocode"]
    assert prime(ctx, live).before(ctx, NAME, ARGS, live, lambda _: False)
    gate = prime(ctx, live)
    live.usage.daily["places"] = 30
    assert gate.before(ctx, NAME, ARGS, live, lambda _: False) is None
    live.usage.daily["places"] = 10
    live.usage._denied["places"] = (datetime.now(UTC).date(), 10, monotonic() - 1)
    assert prime(ctx, live).before(ctx, NAME, ARGS, live, lambda _: False) is None


def test_synthetic_missing_provider_expired_cache_and_mixed_contexts_pass(live: LiveData) -> None:
    ctx = RunContext(uuid4())
    for provider in (None, replace(live, data_mode="synthetic"), replace(live, google=None)):
        assert prime(ctx, live).before(ctx, NAME, ARGS, provider, lambda _: False) is None
    simulated = replace(live, data_mode="synthetic")
    assert prime(ctx, simulated).before(ctx, NAME, ARGS, simulated, lambda _: False) is None
    assert prime(ctx, live).before(ctx, NAME, ARGS, live, None) is None
    assert prime(ctx, live).before(ctx, NAME, ARGS, live, lambda _: True) is None
    for other in (
        replace(ctx, user_id=uuid4()),
        replace(ctx, session_id=uuid4()),
        replace(ctx, run_id=uuid4()),
    ):
        assert prime(ctx, live).before(other, NAME, ARGS, live, lambda _: False) is None


def test_interleaved_or_invalid_requests_clear_prior_proof(live: LiveData) -> None:
    ctx = RunContext(uuid4())
    for name, args in (("search_content", ARGS), (NAME, ARGS | {"limit": 0})):
        gate = prime(ctx, live)
        assert gate.before(ctx, name, args, live, lambda _: False) is None
        assert gate.before(ctx, NAME, ARGS, live, lambda _: False) is None
    gate = LookupGate(LookupProgram("probe", "repeat"))
    changed = ARGS | {"city": "札幌"}
    assert gate.before(ctx, NAME, ARGS, live, lambda _: False) is None
    assert gate.before(ctx, NAME, changed, live, lambda _: False) is None
    gate.after(ctx, NAME, changed, EMPTY)
    gate.after(ctx, NAME, ARGS, EMPTY)
    assert gate.before(ctx, NAME, ARGS, live, lambda _: False) is None


@pytest.mark.asyncio
async def test_executor_stops_only_proven_misses_and_keeps_call_limits(
    live: LiveData, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from backend.services.travel import TravelService
    from backend.tools.travel import TravelToolExecutor
    from scripts.live.triangle import monthly_policy

    database = Mock()
    database.engine.url.render_as_string.return_value = (
        "postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32
    )
    executor = TravelToolExecutor(TravelService(database), live=live, max_calls=3)
    executor.configure_skills(monthly_policy(), evaluation=True)
    dispatch = AsyncMock(return_value=EMPTY)
    monkeypatch.setattr(executor, "_dispatch", dispatch)
    monkeypatch.setattr(executor.catalog, "snapshot_hit", lambda _: False)
    ctx = RunContext(uuid4())
    assert (await executor.execute(ctx, NAME, ARGS)).empty
    skipped = await executor.execute(ctx, NAME, ARGS)
    assert "quota_empty_skipped" in skipped.detail
    assert skipped.data_mode == "snapshot" and skipped.external is None
    assert not executor.stopping_error and dispatch.await_count == 1
    assert (await executor.execute(ctx, NAME, ARGS | {"city": "奈良"})).empty
    assert "tool_call_cap" in (await executor.execute(ctx, NAME, ARGS)).detail
    assert dispatch.await_count == 2
