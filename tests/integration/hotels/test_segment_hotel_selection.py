"""R04/R05/R06/R08：分段候选、完整酒店选择与规范引用使用真实 PostgreSQL。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.domain.conversation import ConversationStateInput
from backend.domain.evidence import EvidenceRecord, evidence_conditions
from backend.domain.execution import RunContext, RuntimeOutcome
from backend.domain.hotel_details import StoredHotelDetails
from backend.domain.hotels import HotelOffer, quote
from backend.domain.itinerary import HotelStay, ItineraryProposal
from backend.domain.plans import StageInput
from backend.domain.travel_request import (
    RequestPatch,
    TravelRequest,
    segment_request,
    trip_segments,
)
from backend.domain.validator import accepted_hotel_budget_checks
from backend.persistence import travel as travel_store
from backend.persistence.models import EvidenceRow, PlanVersionRow
from backend.providers.claude_agent.database_tools import DatabaseTools
from backend.providers.hotel_fixture import load_rates
from backend.services.common import ServiceError, transaction
from backend.services.hotel_selection import HotelSelectionService, record_picks
from backend.services.hotels import HotelService
from backend.services.planning import PlanningService
from backend.services.plans import PlanService
from backend.services.runs import MessageInput, RunService
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from tests.integration.api.test_runs import WaitingRuntime
from tests.integration.travel.test_ask_and_select import KNOWN
from tests.integration.travel.test_conversation_state import create_run, finish
from tests.integration.travel.test_travel import travel_setup as travel_setup
from tests.support.errors import assert_error
from tests.unit.domain.test_multi_city_itinerary import multi_city_example

pytestmark = pytest.mark.integration


async def three_city_quotes(
    travel: TravelService, context: RunContext, *, rooms: int = 1
) -> tuple[TravelRequest, tuple[EvidenceRecord, ...]]:
    changed = await travel.patch_request(
        context,
        RequestPatch.model_validate(
            {
                "expected_revision": (await travel.read_request(context)).revision,
                "set": {
                    "city": "大阪",
                    "rooms": rooms,
                    "end_date": "2026-11-06",
                    "segments": [
                        {"city": "大阪", "arrive": "2026-11-03", "depart": "2026-11-04"},
                        {"city": "京都", "arrive": "2026-11-04", "depart": "2026-11-05"},
                        {"city": "奈良", "arrive": "2026-11-05", "depart": "2026-11-06"},
                    ],
                },
            }
        ),
    )
    records: list[EvidenceRecord] = []
    rates, _ = load_rates()
    now = datetime.now(UTC)
    for segment in trip_segments(changed.request):
        scoped = segment_request(changed.request, segment)
        for index in range(3):
            offer = quote(
                rates[0].model_copy(update={"city": segment.city, "hotel_id": str(index)}),
                scoped,
                now,
            )
            assert offer is not None
            records.append(
                EvidenceRecord(
                    entity_id=str(offer.offer_id),
                    field_path="hotel_offer",
                    value=offer.model_dump(mode="json"),
                    kind="hotel_offer",
                    request_revision=changed.request.revision,
                    conditions=evidence_conditions(scoped, "hotel_offer"),
                    provider="fictional-hotels",
                    source_ref="fixture:segment-hotel-selection",
                    content_version="synthetic-v1",
                    data_mode="fixture",
                    retrieved_at=now,
                    valid_until=offer.expires_at,
                    display_details=StoredHotelDetails(
                        search_total_found=100 + len(records),
                        more_url=f"https://travel.rakuten.co.jp/{segment.arrive}.html",
                        more_url_scope="destination",
                    ),
                )
            )
    await travel.record_evidence(context, records)
    return changed.request, tuple(records)


def test_default_comparison_uses_latest_pool_for_each_stay_in_this_run(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        request, _ = await three_city_quotes(travel, context)
        segments = trip_segments(request)
        prototype = load_rates()[0][0]
        rates = tuple(
            prototype.model_copy(
                update={"city": seg.city, "hotel_id": f"h-{i}", "rate_id": f"{seg.arrive}-{i}"}
            )
            for seg, count in zip(segments, (15, 4, 2), strict=True)
            for i in range(count)
        )
        monkeypatch.setattr("backend.services.hotels.load_rates", lambda: (rates, "synthetic"))
        executor = TravelToolExecutor(travel)
        for seg, count in zip(segments, (15, 4, 2), strict=True):
            found = await executor.execute(
                context,
                "search_hotel_offers",
                {"expected_revision": request.revision, "segment_arrive": str(seg.arrive)},
            )
            assert found.code is None and len(found.evidence_ids) == count
        args = {"component": "hotel_comparison", "expected_revision": request.revision}
        result = await executor.execute(context, "present_travel_result", args)
        assert result.code is None
        groups = result.data["segments"]
        assert isinstance(groups, list)
        assert [len(row["evidence_ids"]) for row in groups] == [10, 4, 2]
        assert result.model_data is not None and "booking_url" not in str(result.model_data)
        clipped = await executor.execute(
            context, "present_travel_result", {**args, "offer_ids": [result.evidence_ids[-1]]}
        )
        assert clipped.evidence_ids == result.evidence_ids
        other = await TravelToolExecutor(travel).execute(context, "present_travel_result", args)
        assert other.code == "validation"
        foreign = await executor.execute(RunContext(uuid4()), "present_travel_result", args)
        assert "context_reuse" in foreign.detail
        monkeypatch.setattr("backend.services.hotels.load_rates", lambda: ((), "no-inventory"))
        empty = await executor.execute(
            context,
            "search_hotel_offers",
            {"expected_revision": request.revision, "segment_arrive": str(segments[0].arrive)},
        )
        assert empty.empty
        revised = await executor.execute(context, "present_travel_result", args)
        updated = revised.data["segments"]
        assert isinstance(updated, list)
        assert [len(row["evidence_ids"]) for row in updated] == [0, 4, 2]

    runner.run(exercise())


def test_three_city_presentation_has_independent_rows_and_accepts_nine_offers(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        executor = TravelToolExecutor(travel)
        result = await executor.execute(
            context,
            "present_travel_result",
            {
                "component": "hotel_comparison",
                "expected_revision": request.revision,
                "offer_ids": [record.entity_id for record in records],
            },
        )
        assert result.code is None
        segments = result.data["segments"]
        assert isinstance(segments, list) and len(segments) == 3
        for index, segment in enumerate(segments):
            assert isinstance(segment, dict)
            assert segment["city"] == ("大阪", "京都", "奈良")[index]
            assert segment["evidence_ids"] == [
                str(record.evidence_id) for record in records[index * 3 : (index + 1) * 3]
            ]
            assert segment["total_found"] == 100 + index * 3
            assert str(segment["check_in"]) in str(segment["more_url"])
            comparison = segment["comparison"]
            assert isinstance(comparison, dict) and comparison["comparable"] is True
        presented = result.data["cards"]
        assert isinstance(presented, list) and len(presented) == 9
        assert await travel.read_request(context) == request

    runner.run(exercise())


def selection_message(revision: int, stays: tuple[HotelStay, ...]) -> MessageInput:
    return MessageInput(
        client_message_id=uuid4(),
        text="按已选的各段酒店规划。",
        expected_revision=revision,
        hotel_stays=stays,
    )


@pytest.mark.parametrize("location", [None, "京都駅"], ids=["city", "search-location"])
def test_search_quote_can_be_selected_after_storage(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], location: str | None
) -> None:
    runner, travel, context = travel_setup
    runtime = WaitingRuntime(RuntimeOutcome(text="合成执行", sdk_session_id="synthetic"))
    service = RunService(travel.database, runtime_factory=lambda _: runtime)

    async def exercise() -> None:
        request = await travel.read_request(context)
        if location is not None:
            request = (
                await travel.patch_request(
                    context,
                    RequestPatch.model_validate(
                        {
                            "expected_revision": request.revision,
                            "set": {"hotel_search_location": location},
                        }
                    ),
                )
            ).request
        records = await HotelService(travel).search(context, request.revision)
        record = records[0]
        assert record.conditions.get("hotel_search_location") == location
        assert request.start_date and request.end_date
        stay = HotelStay(
            check_in=request.start_date,
            check_out=request.end_date,
            hotel_evidence_id=record.evidence_id,
        )
        try:
            submitted = await service.submit(
                context.user_id, context.session_id, selection_message(request.revision, (stay,))
            )
            active = RunContext(context.user_id, context.session_id, submitted.run_id)
            state = await travel.business_context(active)
            assert state["selected_hotel_stays"] == [stay.model_dump(mode="json")]
        finally:
            await service.close()

    runner.run(exercise())


def test_all_selected_stays_survive_model_omission_stage_and_restore(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    runtime = WaitingRuntime(RuntimeOutcome(text="合成执行", sdk_session_id="synthetic"))
    service = RunService(travel.database, runtime_factory=lambda _: runtime)

    async def exercise() -> None:
        request, proposal, records = multi_city_example()
        changed = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": request.model_dump(exclude={"revision"}, exclude_none=True),
                }
            ),
        )
        revision = changed.request.revision
        await travel.record_evidence(context, records)
        message = selection_message(revision, proposal.hotel_stays)
        submitted = await service.submit(context.user_id, context.session_id, message)
        active = RunContext(context.user_id, context.session_id, submitted.run_id)
        omitted = ItineraryProposal.model_validate(
            {"expected_revision": revision, "items": proposal.model_dump(mode="json")["items"]}
        )
        report = await PlanningService(travel).validate(active, omitted)
        assert not any(check.code == "hotel_stay_missing" for check in report.checks)
        state = await travel.business_context(active)
        assert state["selected_hotel_stays"] == [
            stay.model_dump(mode="json") for stay in proposal.hotel_stays
        ]
        explicit_clear = omitted.model_copy(update={"hotel_stays": ()})
        with pytest.raises(ServiceError, match="用户已选择"):
            await PlanningService(travel).validate(active, explicit_clear)
        drafts = PlanService(travel)
        draft = await drafts.stage(
            active,
            StageInput.model_validate(
                {"change": {"kind": "initial", "proposal": omitted.model_dump(exclude_unset=True)}}
            ),
        )
        assert draft.content.hotel_stays == proposal.hotel_stays
        saved = await drafts.confirm(context.user_id, draft.draft_id)
        restored = await PlanService(TravelService(travel.database)).get(
            context.user_id, saved.plan_id
        )
        restored_stays = restored["hotel_stays"]
        assert isinstance(restored_stays, list)
        assert [stay["hotel_evidence_id"] for stay in restored_stays] == [
            str(stay.hotel_evidence_id) for stay in proposal.hotel_stays
        ]
        clears: tuple[dict[str, object], ...] = (
            {"hotel_evidence_id": None},
            {"hotel_stays": []},
        )
        for clear in clears:
            with pytest.raises(ServiceError, match="用户已选择"):
                await drafts.stage(
                    active,
                    StageInput.model_validate(
                        {
                            "change": {
                                "kind": "patch",
                                "plan_id": str(saved.plan_id),
                                "patch": {
                                    "expected_revision": revision,
                                    "base_version": saved.version,
                                    **clear,
                                },
                            }
                        }
                    ),
                )
        # 合成旧行程无住宿引用的恢复点；先在未选择的另一轮留下项目patch缓存。
        async with transaction(travel.database) as db:
            version = await db.get(PlanVersionRow, (saved.plan_id, saved.version))
            assert version is not None
            old_content = saved.content.model_copy(update={"hotel_stays": ()})
            version.payload = saved.model_copy(update={"content": old_content}).model_dump(
                mode="json"
            )
        first_item = saved.content.items[0]
        patch = StageInput.model_validate(
            {
                "change": {
                    "kind": "patch",
                    "plan_id": str(saved.plan_id),
                    "patch": {
                        "expected_revision": revision,
                        "base_version": saved.version,
                        "operations": [
                            {
                                "op": "update",
                                "item_id": str(first_item.item_id),
                                "item": first_item.proposed().model_dump(mode="json"),
                            }
                        ],
                    },
                }
            }
        )
        old = await drafts.stage(RunContext(context.user_id, context.session_id), patch)
        assert not old.content.hotel_stays
        with pytest.raises(ServiceError, match="缓存草稿"):
            await drafts.stage(active, patch)
        await service.cancel(context.user_id, submitted.run_id)
        await asyncio.gather(*tuple(service.tasks.values()))
        await travel.patch_request(
            context,
            RequestPatch.model_validate({"expected_revision": revision, "set": {"budget": 600000}}),
        )
        replay = await service.submit(context.user_id, context.session_id, message)
        assert replay.run_id == submitted.run_id
        altered = message.model_copy(
            update={
                "hotel_stays": (
                    proposal.hotel_stays[0].model_copy(update={"hotel_evidence_id": uuid4()}),
                )
            }
        )
        with pytest.raises(ServiceError, match="同一消息ID"):
            await service.submit(context.user_id, context.session_id, altered)
        await service.close()

    runner.run(exercise())


def test_over_budget_segment_hotel_selection_is_allowed_with_warning(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """用户决定（2026-10-19）：多城市选超预算酒店放行，超出额以警告保留。"""
    runner, travel, context = travel_setup
    runtime = WaitingRuntime(RuntimeOutcome(text="合成执行", sdk_session_id="synthetic"))
    service = RunService(travel.database, runtime_factory=lambda _: runtime)

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        request = (
            await travel.patch_request(
                context,
                RequestPatch.model_validate(
                    {
                        "expected_revision": request.revision,
                        "set": {
                            "lodging_budget": {
                                "amount": {"lower": "1", "upper": "1"},
                                "basis": "per_room_night",
                                "currency": request.currency,
                            }
                        },
                    }
                ),
            )
        ).request
        stays = tuple(
            HotelStay(
                check_in=segment.arrive,
                check_out=segment.depart,
                hotel_evidence_id=records[index * 3].evidence_id,
            )
            for index, segment in enumerate(trip_segments(request))
        )
        submitted = await service.submit(
            context.user_id, context.session_id, selection_message(request.revision, stays)
        )
        assert submitted.run_id
        warnings = accepted_hotel_budget_checks(request, records[0])
        assert [c.code for c in warnings] == ["hotel_over_budget_unaccepted"]
        assert warnings[0].status == "unknown" and "超出原每间每晚预算 +" in warnings[0].message
        await service.cancel(context.user_id, submitted.run_id)
        await asyncio.gather(*tuple(service.tasks.values()))
        await service.close()

    runner.run(exercise())


@pytest.mark.parametrize("bad", ["missing", "dates", "unknown", "revision", "expired"])
def test_incomplete_or_invalid_hotel_selection_never_starts_run(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], bad: str
) -> None:
    runner, travel, context = travel_setup
    service = RunService(travel.database)

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        stays = tuple(
            HotelStay(
                check_in=segment.arrive,
                check_out=segment.depart,
                hotel_evidence_id=records[index * 3].evidence_id,
            )
            for index, segment in enumerate(trip_segments(request))
        )
        if bad == "missing":
            stays = stays[:2]
        elif bad == "dates":
            stays = (stays[0].model_copy(update={"check_out": stays[1].check_out}), *stays[1:])
        elif bad == "unknown":
            stays = (stays[0].model_copy(update={"hotel_evidence_id": uuid4()}), *stays[1:])
        elif bad == "expired":
            async with transaction(travel.database) as db:
                row = await db.get(EvidenceRow, records[0].evidence_id)
                assert row is not None
                row.payload = {
                    **row.payload,
                    "retrieved_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
                    "valid_until": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                }
        message = selection_message(request.revision - (bad == "revision"), stays)
        with pytest.raises(ServiceError) as failed:
            await service.submit(context.user_id, context.session_id, message)
        expected = {
            "missing": (422, "validation", ""),
            "dates": (422, "validation", ""),
            "unknown": (404, "blocked", "evidence_missing"),
            "revision": (409, "conflict", "revision_stale"),
            "expired": (409, "conflict", "evidence_stale:hotel_offer"),
        }[bad]
        assert_error(failed, *expected)
        assert not service.tasks
        assert await travel.read_request(context) == request

    runner.run(exercise())


def test_initial_planning_waits_for_segment_selection_and_stop_hook_does_not_push_past_it(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        request = (
            await travel.patch_request(
                context,
                RequestPatch.model_validate(
                    {
                        "expected_revision": request.revision,
                        "set": {
                            "lodging_budget_unlimited": True,
                            "transport": "transit",
                            # 合并选择卡里的行程信息都已知，这里测试的是选酒店闸门本身
                            "hard_constraints": [
                                "住宿：无要求",
                                "房型：无要求",
                                "床型：无要求",
                                "第一天抵达：10:00",
                                "最后一天离开：18:00",
                            ],
                            "soft_constraints": [
                                "节奏：标准",
                                "平时起床：8:00",
                                "晚上结束：22:00",
                                "同行：朋友",
                            ],
                        },
                    }
                ),
            )
        ).request
        active = await create_run(travel, context, "合成三城市酒店和行程")
        await travel.update_conversation_state(
            active, ConversationStateInput(expected_revision=request.revision, goals=("itinerary",))
        )
        tools = DatabaseTools(asyncio.get_running_loop(), travel.database)
        for name in ("estimate_routes", "validate_itinerary", "stage_plan_change"):
            result = await tools.execute(active, name, {})
            assert result.code == "validation" and result.detail == ("hotel_selection_required",)
        assert tools.executor.calls == 0
        assert await tools.continuation_reason(active, 1) is not None
        result = await tools.execute(
            active,
            "present_travel_result",
            {
                "component": "hotel_comparison",
                "expected_revision": request.revision,
                "offer_ids": [record.entity_id for record in records],
            },
        )
        assert result.code is None
        assert await tools.continuation_reason(active, 1) is None
        state = await travel.business_context(active)
        assert state["awaiting_hotel_selection"] is True
        await finish(travel, active)
        next_turn = await create_run(travel, context, "合成继续查看酒店")
        later = await travel.business_context(next_turn)
        assert not later["awaiting_hotel_selection"]
        assert await tools.continuation_reason(next_turn, 1) is not None
        await finish(travel, next_turn)
        stays = tuple(
            HotelStay(
                check_in=segment.arrive,
                check_out=segment.depart,
                hotel_evidence_id=records[index * 3].evidence_id,
            )
            for index, segment in enumerate(trip_segments(request))
        )
        runtime = WaitingRuntime(RuntimeOutcome(text="合成执行", sdk_session_id="synthetic"))
        service = RunService(travel.database, runtime_factory=lambda _: runtime)
        selected = await service.submit(
            context.user_id, context.session_id, selection_message(request.revision, stays)
        )
        selected_context = RunContext(context.user_id, context.session_id, selected.run_id)
        state = await travel.business_context(selected_context)
        assert not state["requires_hotel_selection"]
        chosen = state["selected_hotel_stays"]
        assert isinstance(chosen, list) and len(chosen) == 3
        # 新语义：各段已选齐后（尚无正式行程），另一轮也按同一份已校验选择规划，不再要求重选；
        # 正式行程保存后才回到“只认本轮选择”。
        other = await travel.business_context(context)
        assert other["selected_hotel_stays"] == chosen and not other["requires_hotel_selection"]
        await service.cancel(context.user_id, selected.run_id)
        await asyncio.gather(*tuple(service.tasks.values()))
        await service.close()

    runner.run(exercise())


@pytest.mark.parametrize("rooms_changed", [False, True], ids=["current", "changed-rooms"])
def test_two_of_three_selected_hotels_waits_across_turns(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    rooms_changed: bool,
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        request, offers = await three_city_quotes(travel, context)
        request = (
            await travel.patch_request(
                context,
                RequestPatch.model_validate({"expected_revision": request.revision, "set": KNOWN}),
            )
        ).request
        prior = await create_run(travel, context, "三段住宿，前两段已选")
        await travel.update_conversation_state(
            prior, ConversationStateInput(expected_revision=request.revision, goals=("itinerary",))
        )
        stays = tuple(
            HotelStay(
                check_in=seg.arrive, check_out=seg.depart, hotel_evidence_id=offer.evidence_id
            )
            for seg, offer in zip(trip_segments(request), offers[::3], strict=True)
        )
        async with transaction(travel.database) as db:
            row = await travel_store.owned_request(db, prior)
            assert row is not None
            assert not await record_picks(db, prior, row, request, (stays[0],), "chat")
            assert not await record_picks(db, prior, row, request, (stays[1],), "assign_confirm")
        await finish(travel, prior)

        active = await create_run(travel, context, "还剩哪段没选？")
        api = HotelSelectionService(travel)
        if rooms_changed:
            revised, fresh = await three_city_quotes(travel, active, rooms=2)
            changed = await travel.business_context(active)
            assert changed["requires_hotel_selection"] and not changed["awaiting_hotel_selection"]
            assert "remaining_hotel_segments" not in changed
            assert all(
                s.selected is None
                for s in (await api.view(active.user_id, active.session_id)).segments
            )
            new_stay = stays[2].model_copy(update={"hotel_evidence_id": fresh[6].evidence_id})
            async with transaction(travel.database) as db:
                row = await travel_store.owned_request(db, active)
                assert row is not None
                assert not await record_picks(db, active, row, revised, (new_stay,), "chat")
            waiting = await travel.business_context(active)
            assert waiting["awaiting_hotel_selection"] and "selected_hotel_stays" not in waiting
            reopened = await api.view(active.user_id, active.session_id)
            assert [s.city for s in reopened.segments if s.selected is None] == ["大阪", "京都"]
            await finish(travel, active)
            return
        view = await api.view(active.user_id, active.session_id)
        assert [s.city for s in view.segments if s.selected is None] == ["奈良"]
        tools = DatabaseTools(asyncio.get_running_loop(), travel.database)
        state = await travel.business_context(active)
        assert state["awaiting_hotel_selection"] is True
        assert state["remaining_hotel_segments"] == [
            {"city": "奈良", "check_in": "2026-11-05", "check_out": "2026-11-06"}
        ]
        assert state["requires_hotel_selection"] and "selected_hotel_stays" not in state
        assert await tools.continuation_reason(active, 1) is None
        blocked = await tools.execute(active, "stage_plan_change", {})
        assert blocked.detail == ("hotel_selection_required",)
        assert blocked.data["remaining_hotel_segments"] == state["remaining_hotel_segments"]
        assert (await travel.business_context(active))["pending_draft"] is None
        async with transaction(travel.database) as db:
            row = await travel_store.owned_request(db, active)
            assert row is not None
            assert await record_picks(db, active, row, request, (stays[2],), "chat")
        completed = await travel.business_context(active)
        assert not completed["requires_hotel_selection"]
        assert completed["selected_hotel_stays"] == [s.model_dump(mode="json") for s in stays]
        assert (await api.view(active.user_id, active.session_id)).state == "complete"
        await finish(travel, active)

    runner.run(exercise())


@pytest.mark.parametrize("case", ["question", "empty"])
def test_missing_segment_candidates_and_budget_question_do_not_start_planning(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    case: str,
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        active = await create_run(travel, context, "合成酒店和行程")
        tools = DatabaseTools(asyncio.get_running_loop(), travel.database)
        await travel.update_conversation_state(
            active,
            ConversationStateInput(
                expected_revision=request.revision,
                goals=("itinerary",),
                awaiting_field="lodging_budget" if case == "question" else None,
            ),
        )
        if case == "question":
            assert await tools.continuation_reason(active, 1) is None
            return
        result = await tools.execute(
            active,
            "present_travel_result",
            {
                "component": "hotel_comparison",
                "expected_revision": request.revision,
                "offer_ids": [record.entity_id for record in records[:6]],
            },
        )
        assert result.code is None
        rows = result.data["segments"]
        assert isinstance(rows, list) and len(rows) == 3
        assert isinstance(rows[2], dict)
        assert rows[2]["city"] == "奈良" and rows[2]["evidence_ids"] == []
        assert rows[2]["comparison"]["comparable"] is False

    runner.run(exercise())


def test_stage_cache_does_not_restore_another_runs_selected_hotels(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    service = RunService(
        travel.database,
        runtime_factory=lambda _: WaitingRuntime(
            RuntimeOutcome(text="合成执行", sdk_session_id="synthetic")
        ),
    )

    async def exercise() -> None:
        request, proposal, records = multi_city_example()
        changed = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": request.model_dump(exclude={"revision"}, exclude_none=True),
                }
            ),
        )
        revision = changed.request.revision
        await travel.record_evidence(context, records)
        original = await service.submit(
            context.user_id, context.session_id, selection_message(revision, proposal.hotel_stays)
        )
        active = RunContext(context.user_id, context.session_id, original.run_id)
        arguments = StageInput.model_validate(
            {
                "change": {
                    "kind": "initial",
                    "proposal": {
                        "expected_revision": revision,
                        "items": proposal.model_dump(mode="json")["items"],
                    },
                }
            }
        )
        drafts = PlanService(travel)
        old = await drafts.stage(active, arguments)
        await service.cancel(context.user_id, original.run_id)
        await asyncio.gather(*tuple(service.tasks.values()))
        replacement = next(
            r for r in records if r.evidence_id == proposal.hotel_stays[0].hotel_evidence_id
        )
        original_offer = HotelOffer.model_validate(replacement.value)
        offer = original_offer.model_copy(update={"offer_id": uuid4()})
        replacement = replacement.model_copy(
            update={
                "evidence_id": uuid4(),
                "entity_id": str(offer.offer_id),
                "value": offer.model_dump(mode="json"),
            }
        )
        await travel.record_evidence(context, (replacement,))
        stays = (
            proposal.hotel_stays[0].model_copy(
                update={"hotel_evidence_id": replacement.evidence_id}
            ),
            *proposal.hotel_stays[1:],
        )
        selected = await service.submit(
            context.user_id, context.session_id, selection_message(revision, stays)
        )
        new = await drafts.stage(
            RunContext(context.user_id, context.session_id, selected.run_id), arguments
        )
        assert new.draft_id != old.draft_id
        assert new.content.hotel_stays == stays
        await service.cancel(context.user_id, selected.run_id)
        await asyncio.gather(*tuple(service.tasks.values()))
        await service.close()

    runner.run(exercise())


def test_nine_full_cards_have_a_bounded_multi_segment_presentation_allowance(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """R03：多段完整链接卡超过旧六卡大小时仍能展示，其他工具限制不变。"""
    runner, travel, context = travel_setup

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        complete = []
        long_url = "https://travel.rakuten.co.jp/hotel/?selection=" + "x" * 950
        for record in records:
            offer = HotelOffer.model_validate(record.value).model_copy(
                update={"offer_id": uuid4(), "booking_url": long_url}
            )
            assert record.display_details is not None
            complete.append(
                record.model_copy(
                    update={
                        "evidence_id": uuid4(),
                        "entity_id": str(offer.offer_id),
                        "value": offer.model_dump(mode="json"),
                        "display_details": record.display_details.model_copy(
                            update={
                                "hotel_info_url": long_url,
                                "plan_list_url": long_url,
                                "reservation_url": long_url,
                            }
                        ),
                    }
                )
            )
        await travel.record_evidence(context, complete)
        result = await TravelToolExecutor(travel).execute(
            context,
            "present_travel_result",
            {
                "component": "hotel_comparison",
                "expected_revision": request.revision,
                "offer_ids": [record.entity_id for record in complete],
            },
        )
        assert result.code is None
        assert 24000 < len(json.dumps(result.payload(), ensure_ascii=False)) < 3 * 24000

    runner.run(exercise())
