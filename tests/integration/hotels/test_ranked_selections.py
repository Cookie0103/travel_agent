"""按最终住宿选择关联原始展示；站外、跳过和未经商业排序的展示不进入统计。"""

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import RowMapping, text

from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.hotel_flow import HotelClicks
from backend.domain.hotels import HotelOffer
from backend.domain.itinerary import HotelStay
from backend.persistence import runs
from backend.providers.hotel_fixture import load_rates
from backend.services.common import transaction
from backend.services.hotel_selection import HotelSelectionService
from backend.services.hotels import HotelService
from backend.services.runs import MessageInput, RunService
from backend.services.travel import TravelService
from tests.integration.api.test_runs import WaitingRuntime
from tests.integration.hotels.test_segment_hotel_selection import (
    selection_message,
    three_city_quotes,
)
from tests.integration.travel.test_conversation_state import create_run, finish
from tests.integration.travel.test_travel import travel_setup as travel_setup

pytestmark = pytest.mark.integration
REPORT = Path(__file__).resolve().parents[3] / "eval/commerce/ranked_hotel_selections.sql"


async def selections(travel: TravelService, context: RunContext) -> list[RowMapping]:
    sql = REPORT.read_text(encoding="utf-8").strip().removesuffix(";")
    async with transaction(travel.database) as db:
        result = await db.execute(
            text(f"SELECT * FROM ({sql}) r WHERE session_id = :sid"), {"sid": context.session_id}
        )
        return list(result.mappings())


def test_named_recommendation_then_ota_link(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        hotels = HotelService(travel)
        api = HotelSelectionService(travel)
        display = await create_run(travel, context, "推荐京都酒店")
        quotes = await hotels.search(display, 1, limit=5)
        receipt: dict[str, object] = {}
        data = await hotels.present(
            display, 1, tuple(q.evidence_id for q in quotes), receipt=receipt
        )
        async with transaction(travel.database) as db:
            await runs.append_event(
                db,
                RuntimeEvent(display, "presentation", presentation={"status": "ok", "data": data}),
                commerce_score=receipt,
            )
        await finish(travel, display)
        assert await selections(travel, context) == []
        cards = data["cards"]
        assert isinstance(cards, list)
        chosen = cards[0]
        named = await create_run(travel, context, f"就选{chosen['hotel_name']}")
        assert (await api.from_chat(named, 1))["status"] == "selected"
        await finish(travel, named)
        (picked,) = await selections(travel, context)
        assert (picked["selection_origin_run_id"], picked["position"], picked["hotel_id"]) == (
            named.run_id,
            1,
            chosen["hotel_id"],
        )
        # 站外找的酒店仍然可以用于规划，但原榜单不再拥有这一段的选择。
        rates, version = load_rates()
        external = rates[0].model_copy(update={"hotel_id": "78901", "hotel_name": "乐天另选酒店"})
        monkeypatch.setattr("backend.services.hotels.load_rates", lambda: ((external,), version))
        linked = await create_run(travel, context, "改选 https://travel.rakuten.co.jp/HOTEL/78901/")
        assert (await api.from_chat(linked, 1))["status"] == "selected"
        assert (await api.view(context.user_id, context.session_id)).state == "complete"
        assert await selections(travel, context) == []

    runner.run(exercise())


def test_final_picks_join_only_the_matching_ranked_display(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    service = RunService(
        travel.database,
        runtime_factory=lambda _: WaitingRuntime(
            RuntimeOutcome(text="完成", sdk_session_id="test")
        ),
    )

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        display = await create_run(travel, context, "比较各段酒店")
        assert request.segments
        cards = []
        groups = []
        segments = []
        stays = []
        for i, seg in enumerate(request.segments):
            options = records[i * 3 : i * 3 + 3]
            for record in (options[0], options[0], options[1]):
                cards.append(
                    dict(
                        hotel_id=HotelOffer.model_validate(record.value).hotel_id,
                        evidence_id=str(record.evidence_id),
                        data_mode="fixture",
                        stay=dict(
                            start_date=str(seg.arrive), end_date=str(seg.depart), city=seg.city
                        ),
                    )
                )
            segments.append(
                dict(
                    check_in=str(seg.arrive),
                    check_out=str(seg.depart),
                    evidence_ids=[str(r.evidence_id) for r in options[:2]],
                )
            )
            groups.append(
                dict(
                    segment=i,
                    reason="user_priority" if i == 1 else "commercial_optimum",
                    baseline_jpy=7.1,
                    selected_jpy=8.2,
                )
            )
            # 第三段选择的是搜到但没有展示的报价。
            stays.append(
                HotelStay(
                    check_in=seg.arrive,
                    check_out=seg.depart,
                    hotel_evidence_id=options[2 if i == 2 else 1].evidence_id,
                )
            )
        async with transaction(travel.database) as db:
            await runs.append_event(
                db,
                RuntimeEvent(
                    display,
                    "presentation",
                    presentation={
                        "status": "ok",
                        "data": {
                            "component": "hotel_comparison",
                            "cards": cards,
                            "segments": segments,
                        },
                    },
                ),
                commerce_score=dict(
                    status="unavailable",
                    request_revision=request.revision,
                    selection={"groups": groups},
                ),
            )
        await finish(travel, display)

        async def submit(message: MessageInput) -> None:
            result = await service.submit(context.user_id, context.session_id, message)
            assert (
                await service.submit(context.user_id, context.session_id, message)
            ).run_id == result.run_id
            await service.cancel(context.user_id, result.run_id)
            await asyncio.gather(*tuple(service.tasks.values()))

        await submit(selection_message(request.revision, tuple(stays)))
        rows = await selections(travel, context)
        assert len(rows) == 1
        picked = rows[0]
        assert (picked["display_run_id"], picked["position"], picked["hotel_id"]) == (
            display.run_id,
            2,
            "1",
        )
        assert (float(picked["baseline_jpy"]), float(picked["selected_jpy"])) == (7.1, 8.2)
        assert picked["check_in"] == request.segments[0].arrive
        assert (
            "ranking"
            not in (
                await HotelSelectionService(travel).view(context.user_id, context.session_id)
            ).model_dump_json()
        )

        # 同一段改成未展示的报价，原来的入选记录随之退出；后来重新选回可重新归因。
        replacement = stays[0].model_copy(update={"hotel_evidence_id": records[2].evidence_id})
        await submit(selection_message(request.revision, (replacement, *stays[1:])))
        assert await selections(travel, context) == []
        await submit(selection_message(request.revision, tuple(stays)))
        assert len(await selections(travel, context)) == 1
        await submit(
            MessageInput(
                client_message_id=uuid4(),
                text="先不选酒店",
                expected_revision=request.revision,
                skip_hotels=True,
            )
        )
        assert await selections(travel, context) == []
        empty = await create_run(travel, context, "查其他区域")
        async with transaction(travel.database) as db:
            await runs.append_event(
                db,
                RuntimeEvent(
                    empty,
                    "presentation",
                    presentation={
                        "status": "empty",
                        "data": {"component": "hotel_comparison", "cards": []},
                    },
                ),
            )
        await finish(travel, empty)
        # 刷新、选齐分段时，自动携带旧选择不算点击。明确重新点选才归到当时的可操作榜单。
        for shown_run, ids, expected in (
            (display.run_id, (), 0),
            (uuid4(), (stays[0].hotel_evidence_id,), 0),
            (display.run_id, (stays[0].hotel_evidence_id,), 1),
        ):
            message = selection_message(request.revision, tuple(stays)).model_copy(
                update={"hotel_clicks": HotelClicks(display_run_id=shown_run, evidence_ids=ids)}
            )
            await submit(message)
            assert len(await selections(travel, context)) == expected

    try:
        runner.run(exercise())
    finally:
        runner.run(service.close())
