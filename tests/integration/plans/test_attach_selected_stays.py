"""先排景点、实际选择报价，再向当前草稿补住宿接驳。"""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.itinerary import HotelStay, RouteInput
from backend.domain.plans import StageInput
from backend.domain.travel_request import RequestPatch
from backend.persistence.catalog import import_catalog
from backend.services.catalog import CatalogService
from backend.services.common import ServiceError
from backend.services.hotels import HotelService
from backend.services.planning import PlanningService
from backend.services.plans import DraftLockInput, PlanService
from backend.services.runs import MessageInput, RunService, RunView
from backend.services.travel import TravelService
from backend.services.views import PlanView
from data.import_catalog import load_snapshot
from tests.integration.plans.test_plans import initial_draft
from tests.integration.travel.test_travel import isolated_travel_setup as isolated_travel_setup
from tests.integration.travel.test_travel import travel_setup as travel_setup
from tests.unit.domain.test_itinerary import item, place

pytestmark = pytest.mark.integration


def test_late_hotel_selection_creates_child_without_moving_original_items(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        async with travel.database.sessions.begin() as db:
            await import_catalog(db, load_snapshot())
        trip = (
            await travel.patch_request(
                context,
                RequestPatch.model_validate(
                    {
                        "expected_revision": 1,
                        "set": {"transport": "walk", "departure_time": "09:00"},
                    }
                ),
            )
        ).request
        runs, plans = RunService(travel.database), PlanService(travel)

        async def send(message: MessageInput) -> RunView:
            result = await runs.submit(context.user_id, context.session_id, message)
            await asyncio.wait_for(asyncio.gather(*tuple(runs.tasks.values())), timeout=15)
            return await runs.get(context.user_id, result.run_id)

        first = await send(
            MessageInput(
                client_message_id=uuid4(),
                text="先不选酒店，先排行程",
                skip_hotels=True,
                expected_revision=trip.revision,
            )
        )
        assert first.business_result and first.business_result.kind == "draft_staged", first.answer
        prior_id = first.business_result.draft_id
        assert prior_id
        before = PlanView.model_validate(await plans.get_draft(context.user_id, prior_id))
        assert before.hotel is None and len(before.cards) == 6
        offers = await HotelService(travel).search(
            context, trip.revision, hotel_id="kyoto-1", limit=1
        )
        chosen = offers[0].evidence_id
        assert trip.start_date and trip.end_date
        update = await send(
            MessageInput(
                client_message_id=uuid4(),
                text="请把选好的酒店补进行程，只改首末站接驳",
                expected_revision=trip.revision,
                visible_draft_id=prior_id,
                hotel_stays=(
                    HotelStay(
                        check_in=trip.start_date, check_out=trip.end_date, hotel_evidence_id=chosen
                    ),
                ),
            )
        )
        assert update.business_result and update.business_result.kind == "draft_staged", (
            update.answer
        )
        new_id = update.business_result.draft_id
        assert isinstance(new_id, UUID) and new_id != prior_id
        after = PlanView.model_validate(await plans.get_draft(context.user_id, new_id))
        assert before.plan_id == after.plan_id and after.base_version == 0
        assert before.cards == after.cards and after.changes == ()
        assert after.hotel_evidence_id == chosen
        transfers = after.validation.model_dump().get("hotel_transfers")
        assert isinstance(transfers, list) and len(transfers) == 4
        assert "11-03" in transfers[0] and "京都御所" in transfers[0] and "18 分钟" in transfers[0]
        assert "11-04" in transfers[1] and "金閣寺" in transfers[1]
        assert "11-04" in transfers[2] and "清水寺" in transfers[2]
        assert "11-05" in transfers[3] and "龍安寺" in transfers[3] and "待核实" in transfers[3]
        assert all("鸭川小筑" in leg for leg in transfers)
        assert update.presentations
        saved = await plans.confirm(context.user_id, new_id)
        assert saved.version == 1 and saved.content.hotel_evidence_id == chosen
        restored = PlanView.model_validate(await plans.get(context.user_id, saved.plan_id))
        assert restored.validation.model_dump()["hotel_transfers"] == transfers

        replacement = (
            await HotelService(travel).search(context, trip.revision, hotel_id="kyoto-2", limit=1)
        )[0].evidence_id
        next_run = await send(
            MessageInput(
                client_message_id=uuid4(),
                text="选用这家酒店",
                expected_revision=trip.revision,
                hotel_stays=(
                    HotelStay(
                        check_in=trip.start_date,
                        check_out=trip.end_date,
                        hotel_evidence_id=replacement,
                    ),
                ),
            )
        )
        assert next_run.business_result and next_run.business_result.draft_id, next_run.answer
        revised = PlanView.model_validate(
            await plans.get_draft(context.user_id, next_run.business_result.draft_id)
        )
        assert revised.base_version == 1 and revised.hotel_evidence_id == replacement
        assert revised.changes == () and before.cards == revised.cards
        assert len(revised.validation.hotel_transfers) == 4
        assert all(
            "东山庭院" in line and "待核实" in line for line in revised.validation.hotel_transfers
        )
        updated = await plans.confirm(context.user_id, next_run.business_result.draft_id)
        assert updated.version == 2 and updated.content.items == saved.content.items

    runner.run(exercise())


def test_hotel_switch_uses_previous_night_for_departure_and_keeps_dinner_reservation(
    isolated_travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = isolated_travel_setup

    async def exercise() -> None:
        days = ["2026-11-03", "2026-11-04", "2026-11-05"]
        trip = (
            await travel.patch_request(
                context,
                RequestPatch.model_validate(
                    {
                        "expected_revision": 1,
                        "set": {
                            "segments": [
                                {"city": "京都", "arrive": days[0], "depart": days[1]},
                                {"city": "京都", "arrive": days[1], "depart": days[2]},
                            ],
                            "transport": "walk",
                            "departure_time": "09:00",
                        },
                    }
                ),
            )
        ).request
        meal = place().model_copy(
            update={
                "place_id": "fixture:dinner",
                "name": "模拟预订餐厅",
                "category": "restaurant",
                "opening_hours": "24/7",
            }
        )
        meal = meal.model_copy(
            update={
                "source": meal.source.model_copy(
                    update={
                        "provider": "synthetic",
                        "source_ref": "fixture:dinner",
                        "data_mode": "synthetic",
                        "attribution": "本测试自编模拟餐厅",
                    }
                )
            }
        )
        async with travel.database.sessions.begin() as db:
            await import_catalog(db, [*load_snapshot(), meal])
        catalog = CatalogService(travel)
        stops = [
            (await catalog.get(context, "places", id)).evidence[0]
            for id in (
                "osm:way/554879249",
                "osm:way/98115917",
                "fixture:dinner",
                "osm:way/98103477",
            )
        ]
        middle = await PlanningService(travel).routes(
            context,
            RouteInput.model_validate(
                {
                    "expected_revision": trip.revision,
                    "legs": [
                        {
                            "from_evidence_id": stops[1].evidence_id,
                            "to_evidence_id": stops[2].evidence_id,
                            "departure": days[1] + "T11:00+09:00",
                        }
                    ],
                }
            ),
        )
        entries = [
            item(stops[0], days[0] + "T12:00+09:00", days[0] + "T13:00+09:00"),
            item(stops[1], days[1] + "T10:00+09:00", days[1] + "T11:00+09:00"),
            item(stops[2], days[1] + "T18:00+09:00", days[1] + "T19:00+09:00", middle[0]),
            item(stops[3], days[2] + "T11:00+09:00", days[2] + "T12:00+09:00"),
        ]
        service = PlanService(travel)
        source = await service.stage(
            context,
            StageInput.model_validate(
                {
                    "change": {
                        "kind": "initial",
                        "proposal": {"expected_revision": trip.revision, "items": entries},
                    }
                }
            ),
        )
        restaurant = next(
            i for i in source.content.items if i.place_evidence_id == stops[2].evidence_id
        )
        locked = await service.draft_locks(
            context.user_id,
            source.draft_id,
            DraftLockInput(expected_version=0, locked_item_ids=(restaurant.item_id,)),
        )
        hotels = HotelService(travel)
        assert trip.segments
        picks = []
        for n, seg in enumerate(trip.segments, start=1):
            offer = (
                await hotels.search(
                    context,
                    trip.revision,
                    hotel_id=f"kyoto-{n}",
                    limit=1,
                    segment_arrive=seg.arrive,
                )
            )[0]
            picks.append(
                HotelStay(
                    check_in=seg.arrive,
                    check_out=seg.arrive + timedelta(days=1),
                    hotel_evidence_id=offer.evidence_id,
                )
            )
        runs = RunService(travel.database)
        result = await runs.submit(
            context.user_id,
            context.session_id,
            MessageInput(
                client_message_id=uuid4(),
                text="请把酒店补进行程",
                expected_revision=trip.revision,
                hotel_stays=tuple(picks),
                visible_draft_id=locked.draft_id,
            ),
        )
        await asyncio.wait_for(asyncio.gather(*tuple(runs.tasks.values())), timeout=15)
        result = await runs.get(context.user_id, result.run_id)
        assert result.business_result and result.business_result.draft_id, result.answer
        revised = PlanView.model_validate(
            await service.get_draft(context.user_id, result.business_result.draft_id)
        )
        assert [(s.check_in, s.hotel_evidence_id) for s in revised.hotel_stays] == [
            (s.check_in, s.hotel_evidence_id) for s in picks
        ]
        dinner = next(c for c in revised.cards if c.item_id == restaurant.item_id)
        assert (
            dinner.locked
            and dinner.start.hour == 18
            and dinner.place_evidence_id == stops[2].evidence_id
        )
        assert dinner.route_evidence_id == middle[0].evidence_id and revised.changes == ()
        labels = revised.validation.hotel_transfers
        assert len(labels) == 4
        assert "鸭川小筑" in labels[0] and "鸭川小筑" in labels[1]
        assert "东山庭院" in labels[2] and "东山庭院" in labels[3]
        assert "模拟预订餐厅 → 东山庭院" in labels[2] and "待核实" in labels[2]

    runner.run(exercise())


def test_two_candidate_drafts_require_explicit_preview_for_hotel_attachment(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        before = await initial_draft(travel, context)
        other = await initial_draft(travel, context)
        assert before.draft_id != other.draft_id
        trip = await travel.read_request(context)
        assert trip.start_date and trip.end_date
        offer = (
            await HotelService(travel).search(context, trip.revision, hotel_id="kyoto-1", limit=1)
        )[0]
        runs = RunService(travel.database)
        selected = await runs.submit(
            context.user_id,
            context.session_id,
            MessageInput(
                client_message_id=uuid4(),
                text="选用这份住宿",
                expected_revision=trip.revision,
                hotel_stays=(
                    HotelStay(
                        check_in=trip.start_date,
                        check_out=trip.end_date,
                        hotel_evidence_id=offer.evidence_id,
                    ),
                ),
            ),
        )
        await asyncio.gather(*tuple(runs.tasks.values()))
        service = PlanService(travel)
        with pytest.raises(ServiceError, match="打开.*预览") as refused:
            await service.stage(
                RunContext(context.user_id, context.session_id, selected.run_id),
                StageInput.model_validate(
                    {
                        "change": {
                            "kind": "attach_selected_stays",
                            "draft_id": before.draft_id,
                            "base_version": 0,
                            "expected_revision": trip.revision,
                        }
                    }
                ),
            )
        assert refused.value.status == 409
        for prior in (before, other):
            view = await service.get_draft(context.user_id, prior.draft_id)
            assert view["version_changed"] is False and view.get("hotel_evidence_id") is None
        await runs.close()

    runner.run(exercise())
