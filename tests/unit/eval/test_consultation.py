import asyncio
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.providers.claude_agent.database_tools import DatabaseTools
from backend.services.travel import TravelService
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import (
    DEFINITIONS,
    TravelToolExecutor,
    live_definitions,
    skill_definitions,
)


def test_pause_registration_limited_to_evaluation() -> None:
    tools = live_definitions(DEFINITIONS)
    candidate = SkillConfig(allow_turn_pause=True)
    with pytest.raises(ValueError):
        candidate.authorize(evaluation=False, dsn="")
    with pytest.raises(ValueError):
        candidate.authorize(evaluation=True, dsn="postgresql://localhost/business")
    assert not any(
        d.name == "pause_for_consultation" for d in skill_definitions(tools, SkillConfig())
    )
    experimental = skill_definitions(tools, candidate)
    assert experimental[:-1] == tools and experimental[-1].name == "pause_for_consultation"


@pytest.mark.asyncio
async def test_only_observed_quote_before_any_action_pauses_one_turn() -> None:
    ctx = RunContext(uuid4())
    other = RunContext(ctx.user_id, ctx.session_id)
    text = "现在只想算一算要少住几晚，不要动原来的订单。"

    async def trusted(current: RunContext) -> str:
        return text if current == ctx else ""

    async def state(_: RunContext) -> dict[str, Any]:
        return dict(
            request={},
            conversation={
                "awaiting_field": None,
                "ready_tasks": ["itinerary"],
                "pending_tasks": ["itinerary"],
                "goal_prompt": "先排个行程",
            },
            requires_hotel_selection=True,
        )

    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    tool.travel = cast(
        TravelService, SimpleNamespace(trusted_user_text=trusted, business_context=state)
    )
    tool.executor = cast(TravelToolExecutor, SimpleNamespace(stopping_error=False, max_calls=None))
    name = "pause_for_consultation"
    args: dict[str, object] = {"quote": "只想算一算"}
    assert (await tool.execute(ctx, name, args)).code == "blocked"
    tool.enable_consultation(ctx)
    assert (await tool.execute(ctx, name, {"quote": "模型杜撰"})).code == "validation"
    assert (await tool.execute(ctx, name, {**args, "action": "cancel"})).code == "validation"
    assert await tool.continuation_reason(ctx, 1)
    assert (await tool.execute(ctx, name, args)).code is None
    assert await tool.continuation_reason(ctx, 1) is None
    assert await tool.continuation_reason(other, 1)
    for action in (
        "search_hotel_offers",
        "update_travel_request",
        "stage_plan_change",
        "hold_hotel",
    ):
        assert (await tool.execute(ctx, action, {})).code == "blocked"
    assert (await tool.execute(ctx, name, args)).code == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["changed", "corrected", "rejected", "unchanged", "skipped", "merge"]
)
async def test_stop_reminder_after_a_narrow_update_does_not_grant_other_writes(
    mode: str,
) -> None:
    from backend.tools.contracts import ToolResult
    from scripts.live.fortnight import recovery

    ctx = RunContext(uuid4())

    async def trusted(_: RunContext) -> str:
        return "只改日期，别再去查了"

    async def state(_: RunContext) -> dict[str, Any]:
        return dict(
            request={},
            requires_hotel_selection=True,
            conversation=dict(
                awaiting_field=None,
                ready_tasks=["itinerary"],
                pending_tasks=["itinerary"],
                goal_prompt="排个行程",
            ),
        )

    attempts = 0
    success = mode in {"changed", "corrected", "merge"}

    async def update(*args: object) -> ToolResult:
        nonlocal attempts
        attempts += 1
        if mode == "merge" and attempts < 3:
            if attempts == 1:
                return ToolResult(
                    {}, code="validation", detail=("service:422", "request_merge_invalid")
                )
            return ToolResult(
                {}, code="blocked", detail=("repeat_blocked", "request_merge_invalid")
            )
        if mode == "rejected" or (mode == "corrected" and attempts == 1):
            return ToolResult({}, code="validation", detail=("schema",))
        return ToolResult(
            dict(
                changed_fields=[] if mode == "unchanged" else ["segments"],
                skipped_fields=["adults"] if mode == "skipped" else [],
            )
        )

    guard = object.__new__(DatabaseTools)
    guard.loop = asyncio.get_running_loop()
    guard.travel = cast(
        TravelService, SimpleNamespace(trusted_user_text=trusted, business_context=state)
    )
    guard.executor = cast(
        TravelToolExecutor, SimpleNamespace(stopping_error=False, max_calls=None, execute=update)
    )
    text = recovery()
    guard.enable_consultation(ctx, after_update=True, reminder=text)
    assert await guard.continuation_reason(ctx, 1) == text
    assert await guard.continuation_reason(ctx, 2) != text
    await guard.execute(ctx, "update_travel_request", {})
    if mode == "merge":
        await guard.execute(ctx, "update_travel_request", {})
    if mode in {"corrected", "merge"}:
        assert (
            await guard.execute(ctx, "pause_for_consultation", {"quote": "别再去查了"})
        ).code == "blocked"
        await guard.execute(ctx, "update_travel_request", {"set": {}})
    result = await guard.execute(ctx, "pause_for_consultation", {"quote": "别再去查了"})
    assert (result.code is None) == success
    assert (await guard.continuation_reason(ctx, 2) is None) == success
    if success:
        assert (await guard.execute(ctx, "search_places", {})).code == "blocked"


def test_only_the_reviewed_reminder_can_be_submitted() -> None:
    from scripts.live.fortnight import recovery

    dsn = "postgresql+psycopg://localhost/travel_agent_eval_" + "a" * 32
    valid = SkillConfig(allow_turn_pause=True, pause_after_update=True, pause_reminder=recovery())
    valid.authorize(evaluation=True, dsn=dsn)
    assert valid.only_pause()
    assert not valid.model_copy(update={"record_reflection": True}).only_pause()
    with pytest.raises(ValueError):
        valid.model_copy(update={"pause_reminder": "自拟提示"}).authorize(evaluation=True, dsn=dsn)
    with pytest.raises(ValueError):
        valid.authorize(evaluation=False, dsn=dsn)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "goal,needs,valid",
    [("hotel_comparison", False, True), ("itinerary", False, True), ("itinerary", True, False)],
)
async def test_preview_cannot_cause_a_full_requery(goal: str, needs: bool, valid: bool) -> None:
    from backend.tools.contracts import ToolResult

    ctx = RunContext(uuid4())

    async def state(_: RunContext) -> dict[str, Any]:
        return dict(
            request={},
            requires_hotel_selection=needs,
            conversation=dict(
                awaiting_field=None,
                ready_tasks=[goal],
                pending_tasks=[goal],
                goal_prompt="请帮忙规划",
            ),
        )

    async def no_card(_: RunContext) -> tuple[None, bool]:
        return None, False

    async def preview(*_: object) -> ToolResult:
        return ToolResult({"preview_only": True}) if valid else ToolResult({}, code="validation")

    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    tool.travel = cast(TravelService, SimpleNamespace(trip_ask=no_card, business_context=state))
    tool.executor = cast(
        TravelToolExecutor, SimpleNamespace(stopping_error=False, max_calls=None, execute=preview)
    )
    await tool.execute(ctx, "search_hotel_offers", {"preview_night": "2027-02-20"})
    assert await tool.continuation_reason(ctx, 1) is None
    await tool.execute(ctx, "search_hotel_offers", {"segment_arrive": "2027-02-14"})
    assert await tool.continuation_reason(ctx, 1) is not None
