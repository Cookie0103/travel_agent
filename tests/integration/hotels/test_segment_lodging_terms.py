"""京都换店按用户原话限价，跨轮重读，页面两段选宿后生成五晚草稿。"""

import asyncio
from uuid import UUID, uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.itinerary import HotelStay
from backend.domain.travel_request import RequestPatch
from backend.persistence.catalog import import_catalog
from backend.services.hotels import ordered_presentation
from backend.services.plans import PlanService
from backend.services.runs import MessageInput, RunService
from backend.services.travel import TravelService
from backend.services.views import HotelPresentation, PlanView
from data.import_catalog import load_snapshot
from tests.integration.api.test_workbench import run_demo
from tests.integration.travel.test_travel import travel_setup as travel_setup

pytestmark = pytest.mark.integration


def test_kyoto_five_nights_chat_cards_and_draft_use_original_offers(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        async with travel.database.sessions.begin() as db:
            await import_catalog(db, load_snapshot())
        # 手填日期在后续对话更新后必须完整保留。
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "segments": [
                            {"city": "京都", "arrive": "2028-12-01", "depart": "2028-12-04"},
                            {"city": "京都", "arrive": "2028-12-04", "depart": "2028-12-06"},
                        ],
                        "transport": "walk",
                    },
                }
            ),
        )
        runs = RunService(travel.database)
        try:
            tiers = await run_demo(runs, context, "前三晚住经济型、后两晚住好一点")
            assert tiers.status == "completed", tiers.answer
            first = await run_demo(runs, context, "前三晚每间每晚最多两万日元，后两晚想住好一点")
            assert first.status == "completed", first.answer
            initial = await travel.read_request(context)
            assert initial.segments and initial.segments[0].lodging_budget
            assert initial.segments[0].lodging_budget.amount.upper == 20000
            assert initial.segments[0].lodging_preference == "经济型"
            assert initial.segments[1].lodging_preference == "住好一点"
            cards: list[dict[str, object]] = []
            for stay in initial.segments:
                for room, price, rating in (("基础房", 9000, 3), ("庭院套房", 11000, 5)):
                    cards.append(
                        {
                            "stay": {
                                "city": stay.city,
                                "start_date": str(stay.arrive),
                                "end_date": str(stay.depart),
                                "rooms": 1,
                            },
                            "currency": "JPY",
                            "room_type": room,
                            "review_average": rating,
                            "total": price * (stay.depart - stay.arrive).days,
                        }
                    )
            assert [c["room_type"] for c in ordered_presentation(cards, initial, ())] == [
                "基础房",
                "庭院套房",
                "庭院套房",
                "基础房",
            ]
            assert (
                not initial.segments[1].lodging_budget_unlimited and initial.lodging_budget is None
            )
            comparison = await run_demo(runs, context, "演示：比较酒店")
            assert comparison.status == "completed", comparison.answer
            payload = comparison.presentations[0]["presentation"]
            assert isinstance(payload, dict)
            hotels = HotelPresentation.model_validate(payload["data"])
            first_row, second_row = hotels.segments
            assert first_row.lodging_budget and first_row.lodging_budget.amount.upper == 20000
            assert second_row.lodging_budget is None and second_row.lodging_preference == "住好一点"
            cheap = next(
                c
                for c in hotels.cards
                if c.evidence_id in first_row.evidence_ids
                and c.lodging_exceeds_lodging_budget is False
            )
            assert any(
                c.evidence_id in first_row.evidence_ids
                and c.nightly_room_prices == ("15000", "22000", "22000")
                and c.lodging_exceeds_lodging_budget is True
                for c in hotels.cards
            )
            suite = next(
                c
                for c in hotels.cards
                if c.evidence_id in second_row.evidence_ids and c.room_type == "庭院套房"
            )
            assert suite.nightly_room_prices == ("24000", "24000")
            assert (
                suite.upgrade_note and "含早餐" in suite.upgrade_note and "贵" in suite.upgrade_note
            )
            followup = await run_demo(runs, context, "还要补充什么条件")
            assert "第2段" in followup.answer and "预算上限" in followup.answer
            changed = await run_demo(runs, context, "不限")
            assert changed.status == "completed", changed.answer
            current = await travel.read_request(context)
            assert current.segments and current.segments[0] == initial.segments[0]
            assert (
                current.segments[1].lodging_budget_unlimited
                and current.segments[1].lodging_preference == "住好一点"
            )
            chosen = tuple(
                HotelStay(
                    check_in=row.check_in,
                    check_out=row.check_out,
                    hotel_evidence_id=card.evidence_id,
                )
                for row, card in ((first_row, cheap), (second_row, suite))
            )
            message = MessageInput(
                client_message_id=uuid4(),
                expected_revision=current.revision,
                hotel_stays=chosen,
                text="我已选齐各住宿段酒店，请按这些酒店统一规划。",
            )
            result = await runs.submit(context.user_id, context.session_id, message)
            await asyncio.wait_for(asyncio.gather(*tuple(runs.tasks.values())), timeout=15)
            staged = await runs.get(context.user_id, result.run_id)
            assert (
                staged.status == "completed"
                and staged.business_result
                and staged.business_result.kind == "draft_staged"
            ), staged.answer
            preview = staged.presentations[0]["presentation"]
            assert isinstance(preview, dict) and isinstance(preview["data"], dict)
            view = PlanView.model_validate(
                await PlanService(travel).get_draft(
                    context.user_id, UUID(str(preview["data"]["draft_id"]))
                )
            )
            assert [s.hotel_evidence_id for s in view.hotel_stays] == [
                cheap.evidence_id,
                suite.evidence_id,
            ]
            assert len({c.start.date() for c in view.cards}) == 6
        finally:
            await runs.close()

    runner.run(exercise())


def test_relaxation_only_updates_its_segment_and_keeps_quotes(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    from backend.domain.choices import ChoiceSelection
    from backend.domain.execution import RuntimeOutcome
    from backend.persistence import runs
    from backend.services.choices import ChoiceService, owned_card
    from backend.services.hotels import HotelService
    from tests.integration.travel.test_conversation_state import create_run

    runner, travel, context = travel_setup

    async def exercise() -> None:
        cap = {"basis": "per_room_night", "currency": "JPY", "amount": {"upper": 6000}}
        changed = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "segments": [
                            {
                                "city": "京都",
                                "arrive": "2028-12-01",
                                "depart": "2028-12-04",
                                "lodging_budget": cap,
                            },
                            {
                                "city": "京都",
                                "arrive": "2028-12-04",
                                "depart": "2028-12-06",
                                "lodging_budget": cap,
                            },
                        ],
                    },
                }
            ),
        )
        trip = changed.request
        assert trip.segments
        query = await create_run(travel, context, "按段比较")
        hotel = HotelService(travel)
        before, _, card1 = await hotel.search_result(
            query, trip.revision, segment_arrive=trip.segments[0].arrive
        )
        other, _, card2 = await hotel.search_result(
            query, trip.revision, segment_arrive=trip.segments[1].arrive
        )
        assert card1 and card2 and card1.choice_id != card2.choice_id
        assert "2028-12-01" in card1.question and "2028-12-04" in card2.question
        async with travel.database.sessions.begin() as db:
            await runs.finish(db, query, RuntimeOutcome(text="是否接受本段放宽？"))
        answer = await create_run(travel, context, "接受第一段")
        async with travel.database.sessions.begin() as db:
            row = await owned_card(db, context.user_id, context.session_id, card1.choice_id)
            await ChoiceService(travel).accept(
                db,
                answer,
                row,
                ChoiceSelection(choice_id=card1.choice_id, option_id="accept"),
                trip.revision,
            )
        updated = await travel.read_request(answer)
        assert updated.segments and updated.segments[0].lodging_budget
        assert updated.segments[0].lodging_budget.amount.upper == 9000
        assert updated.segments[1] == trip.segments[1] and updated.lodging_budget is None
        shown = await hotel.present(
            answer, updated.revision, (before[0].evidence_id, other[0].evidence_id)
        )
        current_display = HotelPresentation.model_validate(shown)
        assert current_display.cards[0].lodging_exceeds_lodging_budget is False
        assert current_display.segments[0].relaxation is None
        assert current_display.relaxation is None
        assert current_display.segments[1].relaxation
        assert current_display.segments[1].relaxation.original_upper == 6000

        # 不受已经处理过的放宽卡影响，后续可以明确收紧原段预算。
        async with travel.database.sessions.begin() as db:
            await runs.finish(db, answer, RuntimeOutcome(text="已确认"))
        runs_service = RunService(travel.database)
        tightened = await run_demo(runs_service, context, "前三晚每间每晚最多五千日元")
        try:
            assert tightened.status == "completed", tightened.answer
            restored = await travel.read_request(context)
            assert restored.segments and restored.segments[0].lodging_budget
            assert restored.segments[0].lodging_budget.amount.upper == 5000
            assert restored.segments[1] == trip.segments[1]
        finally:
            await runs_service.close()

    runner.run(exercise())
