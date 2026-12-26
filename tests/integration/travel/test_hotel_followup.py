"""真实 PostgreSQL 的合并卡点击、同版本查询和原工具展示，不调用模型或外部供应商。"""

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.itinerary import HotelStay
from backend.domain.travel_request import RequestPatch
from backend.providers.claude_agent.database_tools import DatabaseTools
from backend.services.runs import MessageInput, RunService
from backend.services.sessions import DemoLogin
from backend.tools.execution import execute_observed
from backend.tools.travel import DEFINITIONS, TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from scripts.live.triangle import followup_policy
from tests.integration.api.test_runs import WaitingRuntime
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.travel.test_ask_and_select import (
    choice_card,
    finish,
    goals,
    known,
    run_of,
    shown_hotels,
    submit_message,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("withdrawn", [False, True])
def test_submitted_form_runs_comparison_without_choosing_a_hotel(
    postgres_url: URL, withdrawn: bool
) -> None:
    policy = followup_policy()

    async def exercise(business: DatabaseEvaluation) -> None:
        user = await business.sessions.create_demo_user(DemoLogin())
        session = await business.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)
        travel = business.travel
        service = RunService(
            travel.database, runtime_factory=lambda _: WaitingRuntime(RuntimeOutcome(text="x"))
        )
        request = await travel.read_request(root)
        await travel.patch_request(
            root,
            RequestPatch.model_validate(
                {
                    "expected_revision": request.revision,
                    "set": {
                        "city": "京都",
                        "start_date": "2026-11-03",
                        "end_date": "2026-11-05",
                        "adults": 2,
                        "rooms": 1,
                        "child_ages": [],
                        "hard_constraints": ["住宿：无要求", "房型：无要求", "床型：无要求"],
                        "lodging_budget": {
                            "amount": {"upper": "20000"},
                            "basis": "per_room_night",
                            "currency": "JPY",
                        },
                    },
                }
            ),
        )
        first = await run_of(travel, root, "帮我们规划京都两晚的行程，先比较酒店。")
        card = choice_card(await goals(travel, first, "itinerary"))
        assert not await travel.confirmed_hotel_search(first, card.expected_revision)
        await finish(travel, first)
        req = await travel.read_request(root)
        message = submit_message(req, card, "confirm", transport=["any"])
        submitted = await service.submit(
            root.user_id,
            root.session_id,
            message.model_copy(
                update={"text": "确认，但先别展示酒店。" if withdrawn else "好的，按这个选。"}
            ),
        )
        ctx = replace(root, run_id=submitted.run_id)
        try:
            revision = (await travel.read_request(ctx)).revision
            confirmed = await travel.confirmed_hotel_search(ctx, revision)
            assert confirmed is not withdrawn
            assert not await travel.confirmed_hotel_search(ctx, revision + 1)
            assert not await travel.confirmed_hotel_search(replace(ctx, user_id=uuid4()), revision)
            tools = TravelToolExecutor(travel)
            tools.configure_skills(policy, evaluation=True)
            events: list[RuntimeEvent] = []
            name = "search_hotel_offers"
            result = await execute_observed(
                tools,
                ctx,
                name,
                {"expected_revision": revision},
                events.append,
                definition=next(d for d in DEFINITIONS if d.name == name),
            )
            if withdrawn:
                assert "presented" not in str(result.model_payload())
                assert not any(e.kind == "presentation" for e in events)
                return
            assert "presented" in str(result.model_payload())
            assert [e.tool_name for e in events if e.kind == "tool_started"] == [
                name,
                "present_travel_result",
            ]
            (panel,) = [e for e in events if e.kind == "presentation"]
            assert panel.commerce_receipt and panel.tool_name == "present_travel_result"
            after = await travel.business_context(ctx)
            assert not after.get("selected_hotel_stays") and not after["bookings"]
            assert after.get("awaiting_hotel_selection") is True
        finally:
            await service.cancel(root.user_id, ctx.run_id)
            await asyncio.gather(*tuple(service.tasks.values()))
            await service.close()

    in_eval_db(postgres_url, exercise)


@pytest.mark.parametrize("plan_due", [True, False])
def test_verified_hotel_pick_preserves_pending_itinerary(postgres_url: URL, plan_due: bool) -> None:
    skills = followup_policy()

    async def exercise(business: DatabaseEvaluation) -> None:
        user = await business.sessions.create_demo_user(DemoLogin())
        session = await business.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)
        travel = business.travel
        await known(
            travel,
            root,
            city="京都",
            start_date="2026-11-03",
            end_date="2026-11-05",
            adults=2,
            rooms=1,
            child_ages=[],
        )
        service = RunService(
            travel.database, runtime_factory=lambda _: WaitingRuntime(RuntimeOutcome(text="x"))
        )
        old = await run_of(travel, root, "选了酒店再排行程" if plan_due else "仅比较住宿")
        await goals(travel, old, "itinerary" if plan_due else "hotel_comparison")
        offers = await shown_hotels(travel, old)
        request = await travel.read_request(root)
        assert request.start_date and request.end_date
        stay = HotelStay(
            check_in=request.start_date,
            check_out=request.end_date,
            hotel_evidence_id=UUID(str(offers[0]["evidence_id"])),
        )
        await finish(travel, old)
        result = await service.submit(
            root.user_id,
            root.session_id,
            MessageInput(
                client_message_id=uuid4(),
                text="我选这家酒店。",
                expected_revision=request.revision,
                hotel_stays=(stay,),
            ),
        )
        ctx = replace(root, run_id=result.run_id)
        try:
            tools = DatabaseTools(asyncio.get_running_loop(), travel.database, v3_evaluation=True)
            tools.executor.configure_skills(skills, evaluation=True)
            assert not await travel.current_pick_text(old, request.revision)
            assert not await travel.current_pick_text(ctx, request.revision + 1)
            await tools.context_snapshot(ctx)
            assert (tools.receipt_run == ctx) is not plan_due
            if not plan_due:
                assert await tools.continuation_reason(ctx, 1) is None
                refusal = await tools.execute(ctx, "stage_plan_change", {})
                assert refusal.detail == ("receipt_only",)
                assert (await travel.business_context(ctx))["pending_draft"] is None
        finally:
            await service.cancel(root.user_id, ctx.run_id)
            await asyncio.gather(*tuple(service.tasks.values()))
            await service.close()

    in_eval_db(postgres_url, exercise)
