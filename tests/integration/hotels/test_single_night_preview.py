"""单晚预览不落库，不覆盖同轮整段候选，不能据此选择酒店。"""

import asyncio
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from backend.domain.execution import RunContext
from backend.domain.hotels import HotelRate
from backend.persistence.models import (
    BookingRow,
    ChoiceCardRow,
    EvidenceRow,
    PlanDraftRow,
    TravelRequestRow,
)
from backend.services.common import transaction
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor

pytestmark = pytest.mark.integration


def test_single_night_preview_preserves_current_hotel_pool(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, context = travel_setup
    rate = HotelRate(
        hotel_id="fake",
        rate_id="sample",
        hotel_name="合成甲旅馆",
        room_type="禁烟双床房",
        base_per_room_night=Decimal(12000),
        tax_per_room_night=Decimal(1000),
        fee_per_room_night=Decimal(0),
        max_guests_per_room=2,
        breakfast=False,
        refundable=True,
        available_from=date(2026, 11, 3),
        available_until=date(2026, 11, 5),
    )
    monkeypatch.setattr("backend.services.hotels.load_rates", lambda: ((rate,), "fixture"))
    executor = TravelToolExecutor(travel)

    async def snapshot() -> tuple[object, ...]:
        async with transaction(travel.database) as db:
            request = await db.get(TravelRequestRow, context.session_id)
            assert request
            counts = []
            for model in (EvidenceRow, ChoiceCardRow, BookingRow, PlanDraftRow):
                counts.append(
                    await db.scalar(
                        select(func.count())
                        .select_from(model)
                        .where(model.session_id == context.session_id)
                    )
                )
            return (request.revision, request.conditions, request.request_details, *counts)

    async def exercise() -> None:
        query = "search_hotel_offers"
        args: dict[str, object] = {"expected_revision": 1}
        preview = {**args, "preview_night": "2026-11-04"}
        initial = await snapshot()
        result = await executor.execute(context, query, preview)
        assert result.code is None and not result.empty and not result.evidence_ids
        assert not executor.hotel_candidates and await snapshot() == initial
        whole = await executor.execute(context, query, args)
        assert whole.code is None and len(whole.evidence_ids) == 1
        before = await snapshot()
        assert before != initial
        again = await executor.execute(context, query, preview)
        assert again.code is None and not again.empty and not again.evidence_ids
        assert await snapshot() == before
        panel = await executor.execute(
            context, "present_travel_result", {**args, "component": "hotel_comparison"}
        )
        assert panel.code is None and panel.evidence_ids == whole.evidence_ids
        cards = panel.data["cards"]
        assert isinstance(cards, list) and Decimal(str(cards[0]["total"])) == Decimal(26000)
        assert (await travel.read_request(context)).revision == 1

    runner.run(exercise())
