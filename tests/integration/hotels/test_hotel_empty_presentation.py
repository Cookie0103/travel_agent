"""真实PG：酒店三态持久展示、离线空结果与守卫，不新增写入/订单。"""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.travel_request import RequestPatch
from backend.persistence.models import EvidenceRow, PlanRow, PlanVersionRow, RunEventRow
from backend.providers.hotel_fixture import load_rates
from backend.services.common import ServiceError, transaction
from backend.services.runs import RunService
from backend.services.travel import TravelService
from backend.services.views import HotelPresentation
from backend.tools.execution import execute_observed
from backend.tools.travel import DEFINITIONS, TravelToolExecutor
from eval.commerce.parameters import load_parameters
from eval.commerce.trials import evaluate
from tests.integration.api.test_workbench import run_demo
from tests.support.errors import assert_error

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("state", ["success", "empty", "failure"])
def test_three_hotel_states_survive_runservice_restart_and_owner_checks(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    state: str,
) -> None:
    runner, travel, context = travel_setup
    if state == "empty":
        monkeypatch.setattr("backend.services.hotels.load_rates", lambda: ((), "synthetic-empty"))
    elif state == "failure":

        def fail() -> None:
            raise OSError("synthetic-private-path")

        monkeypatch.setattr("backend.services.hotels.load_rates", fail)

    async def exercise() -> None:
        service = RunService(travel.database, trace_directory=tmp_path)
        run = await run_demo(service, context, "演示：比较酒店")
        assert run.status == ("failed" if state == "failure" else "completed")
        assert run.error_code == ("unavailable" if state == "failure" else None)
        assert len(run.presentations) == 1
        event = run.presentations[0]
        event_context, payload = event["context"], event["presentation"]
        assert isinstance(event_context, dict) and isinstance(payload, dict)
        assert event_context["session_id"] == str(context.session_id)
        panel = HotelPresentation.model_validate(payload["data"])
        assert bool(panel.cards) == (state == "success")
        if state != "success":
            assert not panel.comparison.comparable and not panel.comparison.lowest_offer_ids
        if state == "empty":
            assert "没有找到" in run.answer
            assert payload["status"] == "empty" and "已查到候选报价" not in str(payload)
        assert "synthetic-private" not in str(run)
        restarted = RunService(travel.database)
        restored = await restarted.get(context.user_id, run.run_id)
        assert restored.presentations == run.presentations
        async with transaction(travel.database) as db:
            private = await db.scalar(
                select(RunEventRow.commerce_score).where(
                    RunEventRow.run_id == run.run_id,
                    RunEventRow.payload["kind"].as_string() == "presentation",
                )
            )
        assert private is not None
        trace = tmp_path / str(context.user_id) / str(context.session_id) / f"{run.run_id}.jsonl"
        spans = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        observation = next(s for s in spans if s["name"] == "hotel.recommendation")
        attrs = observation["attributes"]
        assert attrs["langfuse.observation.metadata.status"] == private["status"]
        assert attrs.get("langfuse.observation.metadata.total_jpy") == private["total_jpy"]
        assert "commission" not in str(attrs) and "hotel_id" not in str(attrs)
        assert (
            private["status"]
            == {"success": "scored", "empty": "empty", "failure": "unavailable"}[state]
        )
        if state == "success":
            assert isinstance(private["total_jpy"], float) and private["total_jpy"] > 0
            current = await travel.read_request(context)
            replay = evaluate(
                [payload["data"]],
                current.model_dump(mode="json"),
                load_parameters(),
                current_terms=True,
            )
            assert replay["passed"] and replay["total_jpy"] == private["total_jpy"]
            assert private["source"] == "fixture-reference-v1"
            audit = private["selection"]
            assert isinstance(audit, dict)
            selected = audit["groups"][0]
            assert selected["selected_jpy"] == private["total_jpy"]
            assert selected["shown_count"] == len({c.hotel_id for c in panel.cards})
            assert selected["candidate_count"] >= selected["shown_count"]
            assert "commerce_receipt" not in str(restored.presentations)

        elif state == "empty":
            assert private["total_jpy"] == 0.0
        else:
            assert private["total_jpy"] is None
        assert "commerce_score" not in str(restored.presentations)
        with pytest.raises(ServiceError) as failed:
            await restarted.get(uuid4(), run.run_id)
        assert_error(failed, 404, "blocked")
        async with transaction(travel.database) as db:
            assert (
                await db.scalar(
                    select(func.count())
                    .select_from(PlanVersionRow)
                    .join(PlanRow)
                    .where(PlanRow.session_id == context.session_id)
                )
                == 0
            )
            count = await db.scalar(
                select(func.count())
                .select_from(EvidenceRow)
                .where(EvidenceRow.session_id == context.session_id)
            )
            assert (count or 0) > 0 if state == "success" else count == 0
        await service.close()
        await restarted.close()

    runner.run(exercise())


@pytest.mark.parametrize("second_verified", [False, True])
def test_quoted_segments_report_empty_only_when_no_card_is_displayed(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
    second_verified: bool,
) -> None:
    runner, travel, context = travel_setup
    rates, _ = load_rates()
    first = rates[0].model_copy(update={"room_type": "标准间"})
    second = rates[1].model_copy(
        update={"city": "大阪", "room_type": "禁烟双床房" if second_verified else "标准间"}
    )
    monkeypatch.setattr("backend.services.hotels.load_rates", lambda: ((first, second), "fixture"))

    async def exercise() -> None:
        update = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "segments": [
                            {"city": "京都", "arrive": "2026-11-03", "depart": "2026-11-04"},
                            {"city": "大阪", "arrive": "2026-11-04", "depart": "2026-11-05"},
                        ],
                        "hard_constraints": ["住宿：独立房间", "房型：禁烟", "床型：无要求"],
                        "lodging_budget": {
                            "amount": {"upper": "10000"},
                            "basis": "per_room_night",
                            "currency": "JPY",
                        },
                    },
                }
            ),
        )
        executor = TravelToolExecutor(travel)
        revision = update.request.revision
        for segment in update.request.segments or ():
            found = await executor.execute(
                context,
                "search_hotel_offers",
                {"expected_revision": revision, "segment_arrive": segment.arrive.isoformat()},
            )
            assert found.code is None and not found.empty and len(found.evidence_ids) == 1
        events: list[RuntimeEvent] = []
        result = await execute_observed(
            executor,
            context,
            "present_travel_result",
            {"expected_revision": revision, "component": "hotel_comparison"},
            events.append,
            definition=next(d for d in DEFINITIONS if d.name == "present_travel_result"),
        )
        expected = "ok" if second_verified else "empty"
        assert result.code is None and result.model_payload()["status"] == expected
        assert ("已查到候选报价" in str(result.model_payload()["warnings"])) != second_verified
        assert events[-2].result_empty == (not second_verified)
        panel = events[-1].presentation
        assert panel and panel["status"] == expected and panel["error"] is None
        data = HotelPresentation.model_validate(panel["data"])
        assert len(data.cards) == len(result.evidence_ids) == int(second_verified)
        assert [len(s.evidence_ids) for s in data.segments] == [0, int(second_verified)]
        assert all(s.relaxation and s.relaxation.in_budget == 1 for s in data.segments)

    runner.run(exercise())


def test_failure_panel_keeps_budget_revision_and_unknown_id_guards_without_quotes(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, travel, context = travel_setup

    def never_query() -> None:
        pytest.fail("guard must reject before quoting")

    monkeypatch.setattr("backend.services.hotels.load_rates", never_query)

    async def exercise() -> None:
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "budget": "50000",
                        "lodging_budget": {
                            "amount": {"lower": "30000", "upper": "30000"},
                            "currency": "JPY",
                            "basis": "per_room_night",
                        },
                    },
                }
            ),
        )
        executor = TravelToolExecutor(travel)
        operations: tuple[tuple[str, dict[str, object], str], ...] = (
            ("search_hotel_offers", {"expected_revision": 1}, "conflict"),
            ("search_hotel_offers", {"expected_revision": 2}, "conflict"),
            (
                "present_travel_result",
                {
                    "component": "hotel_comparison",
                    "expected_revision": 2,
                    "offer_ids": [str(uuid4())],
                },
                "conflict",
            ),
            ("refresh_hotel_offer", {"expected_revision": 2, "offer_id": str(uuid4())}, "blocked"),
        )
        for name, args, code in operations:
            events: list[RuntimeEvent] = []
            result = await execute_observed(
                executor,
                context,
                name,
                args,
                events.append,
                definition=next(d for d in DEFINITIONS if d.name == name),
            )
            assert result.code == code
            # F2的闭合诊断不含报价；其他工具的失败仍必须空正文。
            assert result.data == (
                {"choice_card": "none", "attempts": 0, "auto_retried": False}
                if name == "search_hotel_offers"
                else {}
            )
            assert events[-1].kind == "presentation"
            assert "cards': []" in str(events[-1].presentation)
        request = await travel.read_request(context)
        assert request.revision == 2 and str(request.budget) == "50000"
        assert (
            request.lodging_budget is not None
            and str(request.lodging_budget.amount.lower) == "30000"
        )
        async with transaction(travel.database) as db:
            assert (
                await db.scalar(
                    select(func.count())
                    .select_from(EvidenceRow)
                    .where(EvidenceRow.session_id == context.session_id)
                )
                == 0
            )
            assert (
                await db.scalar(
                    select(func.count())
                    .select_from(PlanVersionRow)
                    .join(PlanRow)
                    .where(PlanRow.session_id == context.session_id)
                )
                == 0
            )

    runner.run(exercise())


def test_delayed_sdk_presentation_keeps_the_original_budget_revision_and_replays(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    tmp_path: Path,
) -> None:
    from backend.persistence import runs
    from backend.providers.claude_agent.database_tools import database_tools
    from backend.providers.claude_agent.events import EventReader, save_event
    from backend.services.hotel_commerce import product_scoring
    from backend.services.hotel_shortlist import replay_group

    runner, travel, owner = travel_setup

    async def exercise() -> None:
        async with transaction(travel.database) as db:
            row = await runs.create(
                db, owner.user_id, owner.session_id, uuid4(), "推荐京都酒店", "offline"
            )
            ctx = RunContext(owner.user_id, owner.session_id, row.id)
        args = {
            "component": "hotel_comparison",
            "expected_revision": 1,
        }
        # 使用 SDK 的实际工具桥连本地 PG，不启动模型或供应商调用。
        dsn = travel.database.engine.url.render_as_string(hide_password=False)
        events: list[RuntimeEvent] = []
        async with database_tools(dsn) as sdk_tools:
            found = await sdk_tools.execute(ctx, "search_hotel_offers", {"expected_revision": 1})
            assert found.code is None and found.evidence_ids
            result = await execute_observed(
                sdk_tools,
                ctx,
                "present_travel_result",
                args,
                events.append,
                definition=next(d for d in DEFINITIONS if d.name == "present_travel_result"),
            )
            targeted = await sdk_tools.execute(
                ctx,
                "search_hotel_offers",
                {"expected_revision": 1, "segment_arrive": "2026-11-03", "limit": 2},
            )
            assert targeted.code is None
            partial = await sdk_tools.execute(ctx, "present_travel_result", args)
            assert partial.commerce_receipt is not None
            partial_selection = partial.commerce_receipt["selection"]
            assert isinstance(partial_selection, dict)
            partial_group = partial_selection["groups"][0]
            assert partial_group["candidate_count"] == 2
            assert partial_group["reason"] == "limited_search"
        assert result.code is None and result.commerce_receipt is not None
        assert not any(
            key in str(result.payload())
            for key in ("replay", "cashback", "commission", "selected_jpy")
        )
        shown = next(e for e in events if e.kind == "presentation")
        path = tmp_path / "sdk-event"
        save_event(path, shown)
        restored: list[RuntimeEvent] = []
        EventReader(path, ctx, restored.append).drain()
        await travel.patch_request(
            ctx, RequestPatch.model_validate({"expected_revision": 1, "set": {"budget": "1000"}})
        )
        assert (await travel.read_request(ctx)).revision == 2
        queue: asyncio.Queue[RuntimeEvent | None] = asyncio.Queue()
        queue.put_nowait(restored[0])
        queue.put_nowait(None)
        service = RunService(travel.database)
        await service._persist_events(ctx, queue, transient=True)
        async with transaction(travel.database) as db:
            record = (
                await db.scalars(select(RunEventRow).where(RunEventRow.run_id == ctx.run_id))
            ).one()
            assert "commerce_receipt" not in record.payload
            receipt = record.commerce_score
            assert receipt is not None and receipt["request_revision"] == 1
            selection = receipt["selection"]
            assert isinstance(selection, dict)
            group = selection["groups"][0]
            candidates = found.data["offers"]
            displayed = result.data["cards"]
            assert isinstance(candidates, list) and isinstance(displayed, list)
            assert group["candidate_count"] == len({c["hotel_id"] for c in candidates}) == 6
            assert group["shown_count"] == len({c["hotel_id"] for c in displayed})
            assert replay_group(group, product_scoring())["selected_jpy"] == receipt["total_jpy"]
        await service.close()

    runner.run(exercise())
