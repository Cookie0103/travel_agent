"""隔离 PG 的真实展示和点击。仅在两个运行层注入空答失败，不使用模型。"""

import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import URL

from backend.agent.runtime import EventSink
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.hotel_flow import HotelClicks
from backend.domain.itinerary import HotelStay
from backend.persistence import runs
from backend.persistence import travel as requests
from backend.services.common import transaction
from backend.services.runs import MessageInput, RunService
from backend.services.sessions import DemoLogin
from backend.services.travel import TravelService
from backend.tools.execution import execute_observed
from backend.tools.travel import DEFINITIONS, TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.evolve.pick_receipt import acknowledge, recover
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.travel.test_ask_and_select import finish, goals, known, run_of
from tests.support.fakes import FakeRuntime

pytestmark = pytest.mark.integration


class FailedWorker(FakeRuntime):
    """同一次执行保留两条相互独立的记录，应用层不转发 worker 的终态。"""

    observed_events: tuple[RuntimeEvent, ...] = ()
    receipt_service: TravelService | None = None

    async def execute(
        self,
        context: RunContext,
        prompt: str,
        sdk_session_id: str | None,
        emit: EventSink,
        cancelled: asyncio.Event,
    ) -> RuntimeOutcome:
        if self.receipt_service and not cancelled.is_set():
            reply = await acknowledge(self.receipt_service, context)
            if reply and not cancelled.is_set():
                emit(RuntimeEvent(context, "text", text=reply))
                return RuntimeOutcome(reply, sdk_session_id or str(uuid4()))
        self.observed_events = (
            RuntimeEvent(context, "started"),
            RuntimeEvent(context, "failed", code="provider_error"),
        )
        return await super().execute(context, prompt, sdk_session_id, emit, cancelled)


async def _pick(
    business: DatabaseEvaluation,
    variant: str,
    *,
    existing: RunContext | None = None,
    direct: bool = False,
) -> tuple[RunContext, tuple[RuntimeEvent, ...]]:
    travel = business.travel
    if existing is None:
        user = await business.sessions.create_demo_user(DemoLogin())
        session = await business.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)
        req = await known(
            travel,
            root,
            city="京都",
            start_date="2026-11-03",
            end_date="2026-11-05",
            adults=2,
            rooms=1,
            child_ages=[],
        )
    else:
        root = existing
        req = await travel.read_request(root)
    assert req.start_date and req.end_date
    display = await run_of(
        travel, root, "请比较酒店再排景点" if variant == "other_goal" else "请帮忙比较酒店"
    )
    if variant != "missing_goal":
        await goals(travel, display, "itinerary" if variant == "plan" else "hotel_comparison")
    executor = TravelToolExecutor(travel)
    args: dict[str, object] = {"expected_revision": req.revision}
    found = await executor.execute(display, "search_hotel_offers", args)
    offers = found.data["offers"]
    assert isinstance(offers, list) and offers
    emitted: list[RuntimeEvent] = []
    name = "present_travel_result"
    result = await execute_observed(
        executor,
        display,
        name,
        {**args, "component": "hotel_comparison", "offer_ids": [o["offer_id"] for o in offers]},
        emitted.append,
        definition=next(d for d in DEFINITIONS if d.name == name),
    )
    assert result.code is None and any(e.kind == "presentation" for e in emitted)
    async with transaction(travel.database) as db:
        for e in emitted:
            if variant != "no_panel" or e.kind != "presentation":
                await runs.append_event(db, e)
    await finish(travel, display)
    eid = UUID(str(offers[0]["evidence_id"]))
    click = HotelClicks(
        display_run_id=uuid4() if variant == "wrong_display" else display.run_id,
        evidence_ids=(eid,),
    )
    error = RuntimeOutcome(
        code="blocked", reason="budget_limit" if variant == "budget" else "local_guard"
    )
    runtime = FailedWorker(error, ("部分答复",) if variant == "partial" else ())
    if direct:
        runtime.receipt_service = travel
    service = RunService(travel.database, runtime_factory=lambda _: runtime)
    try:
        msg = MessageInput(
            client_message_id=uuid4(),
            expected_revision=req.revision,
            text="我选这家酒店。" if variant != "extra" else "我选这家酒店。帮我预订。",
            hotel_stays=(
                HotelStay(check_in=req.start_date, check_out=req.end_date, hotel_evidence_id=eid),
            ),
            hotel_clicks=click if variant != "legacy" else None,
        )
        view = await service.submit(root.user_id, root.session_id, msg)
        await asyncio.gather(*tuple(service.tasks.values()))
        context = replace(root, run_id=view.run_id)
    finally:
        await service.close()
    if variant == "stale":
        async with transaction(travel.database) as db:
            row = await requests.owned_request(db, context)
            assert row is not None
            row.revision += 1
    if variant in ("expired", "wrong_offer"):
        async with transaction(travel.database) as db:
            (record,) = await requests.find_evidence(db, context, [eid])
            if variant == "expired":
                record.invalidated = True
            else:
                record.payload = {**record.payload, "entity_id": str(uuid4())}
    if variant == "superseded":
        await finish(travel, await run_of(travel, root, "不选了"))
    return context, runtime.observed_events


def test_only_real_recent_commit_can_issue_a_separate_receipt(postgres_url: URL) -> None:
    async def exercise(business: DatabaseEvaluation) -> None:
        for variant in (
            "click",
            "legacy",
            "plan",
            "missing_goal",
            "other_goal",
            "wrong_display",
            "no_panel",
            "budget",
            "partial",
            "wrong_offer",
            "extra",
            "stale",
            "expired",
            "superseded",
        ):
            ctx, events = await _pick(business, variant)
            travel = business.travel
            saved = await recover(travel, ctx, events)
            if variant in ("click", "legacy"):
                assert saved == "已记录你的酒店选择，尚未预订或付款。", variant
                assert await recover(travel, ctx, ()) is None
                future = tuple(
                    replace(e, occurred_at=e.occurred_at + timedelta(days=1)) for e in events
                )
                assert await recover(travel, ctx, future) is None
                assert await recover(travel, replace(ctx, user_id=uuid4()), events) is None
                async with transaction(travel.database) as db:
                    run = await runs.owned(db, ctx.user_id, ctx.run_id)
                    assert (
                        run
                        and run.status == "failed"
                        and run.error_code == "blocked"
                        and not run.answer
                    )
                    assert run.last_sequence == 2
            else:
                assert saved is None, variant

    in_eval_db(postgres_url, exercise)


def test_two_selections_around_a_changed_request(postgres_url: URL) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import select

    from backend.domain.travel_request import RequestPatch
    from backend.persistence.models import BookingRow, SupplierOrderRow
    from backend.services.conversation import active_hotel_flow
    from eval.v3.facts import hotel_picks

    async def exercise(business: DatabaseEvaluation) -> None:
        travel = business.travel
        for fields in ({"end_date": "2026-11-06"}, {"child_ages": [8]}):
            before, first = await _pick(business, "click")
            assert await recover(travel, before, first)
            async with transaction(travel.database) as db:
                old = await hotel_picks(db, before)
            assert len(old) == 1
            current = await travel.read_request(before)
            updated = await travel.patch_request(
                RunContext(before.user_id, before.session_id),
                RequestPatch.model_validate(dict(expected_revision=current.revision, set=fields)),
            )
            assert updated.request.revision > current.revision
            assert await recover(travel, before, first) is None
            async with transaction(travel.database) as db:
                # hotel_picks 仅按住宿日期取历史选择。需用业务接口核实全条件与报价时效。
                row = await requests.read_request(db, before)
                assert row is not None
                usable, quotes = await active_hotel_flow(
                    db, row, before, updated.request, datetime.now(UTC)
                )
                assert not usable.picks and not quotes
                previous = next(iter(old.values()))
                (record,) = await requests.find_evidence(db, before, [previous.evidence_id])
                assert record.invalidated
            after, last = await _pick(business, "click", existing=before)
            assert await recover(travel, after, last)
            assert await recover(travel, before, first) is None
            async with transaction(travel.database) as db:
                new = await hotel_picks(db, after)
                assert len(new) == 1
                assert next(iter(new.values())).evidence_id != next(iter(old.values())).evidence_id
                for ctx in (before, after):
                    run = await runs.owned(db, ctx.user_id, ctx.run_id)
                    assert run and run.error_code == "blocked" and not run.answer
                assert await db.scalar(select(BookingRow).limit(1)) is None
                assert await db.scalar(select(SupplierOrderRow).limit(1)) is None

    in_eval_db(postgres_url, exercise)


def test_validated_click_gets_a_real_reply_before_the_worker(postgres_url: URL) -> None:
    from backend.domain.travel_request import RequestPatch

    async def exercise(business: DatabaseEvaluation) -> None:
        travel = business.travel

        async def confirm(previous: RunContext | None = None) -> RunContext:
            ctx, events = await _pick(business, "click", existing=previous, direct=True)
            assert not events
            async with transaction(travel.database) as db:
                run = await runs.owned(db, ctx.user_id, ctx.run_id)
                assert run and run.status == "completed" and not run.error_code
                assert run.answer == "已记录你的酒店选择，尚未预订或付款。"
                recorded = await runs.events(db, ctx.run_id, 0)
                assert [e.payload["kind"] for e in recorded] == ["started", "text", "completed"]
            assert await acknowledge(travel, ctx) is None
            return ctx

        for changes in ({"end_date": "2026-11-06"}, {"child_ages": [8]}):
            ctx = await confirm()
            current = await travel.read_request(ctx)
            await travel.patch_request(
                RunContext(ctx.user_id, ctx.session_id),
                RequestPatch.model_validate(dict(expected_revision=current.revision, set=changes)),
            )
            await confirm(ctx)
        for variant in ("plan", "other_goal", "extra", "no_panel", "wrong_display", "missing_goal"):
            ctx, _ = await _pick(business, variant, direct=True)
            async with transaction(travel.database) as db:
                run = await runs.owned(db, ctx.user_id, ctx.run_id)
                assert run and run.status == "failed" and not run.answer, variant

    in_eval_db(postgres_url, exercise)
