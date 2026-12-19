"""按最终住宿选择关联原始展示；站外、跳过和未经商业排序的展示不进入统计。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import RowMapping, text

from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.hotel_flow import HotelClicks
from backend.domain.hotels import HotelOffer
from backend.domain.itinerary import HotelStay
from backend.persistence import runs
from backend.providers.hotel_fixture import load_rates
from backend.services.common import transaction
from backend.services.hotel_commerce import product_scoring, product_terms
from backend.services.hotel_selection import HotelSelectionService
from backend.services.hotels import HotelService
from backend.services.runs import MessageInput, RunService
from backend.services.travel import TravelService
from eval.commerce.hotel_funnel import issued_segments, report_sql
from tests.integration.api.test_runs import WaitingRuntime
from tests.integration.hotels.test_segment_hotel_selection import (
    selection_message,
    three_city_quotes,
)
from tests.integration.travel.test_conversation_state import create_run, finish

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


@pytest.mark.parametrize(
    "external_message",
    ["改选 https://travel.rakuten.co.jp/HOTEL/{hotel_id}/", "我在乐天另外选了{hotel_name}"],
)
def test_tenth_recommendation_counts_only_when_selected_in_app(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
    external_message: str,
) -> None:
    runner, travel, context = travel_setup
    originals, version = load_rates()
    rates = tuple(
        originals[0].model_copy(
            update={
                "hotel_id": str(70000 + n),
                "rate_id": f"offer-{n}",
                "hotel_name": f"京都旅宿{n:02d}号",
            }
        )
        for n in range(15)
    )
    travel.display_scoring = replace(
        product_scoring(),
        resolve=lambda card: replace(
            product_terms(card), minutes=8.0, fixture_rating=4.2, fixture_reviews=90
        ),
        market_version="test-fifteen-hotels",
    )
    monkeypatch.setattr("backend.services.hotels.load_rates", lambda: (rates, version))

    async def exercise() -> None:
        hotels, selections_api = HotelService(travel), HotelSelectionService(travel)
        display = await create_run(travel, context, "推荐京都酒店")
        quotes, _, _ = await hotels.search_result(display, 1)
        assert len(quotes) == 15
        receipt: dict[str, object] = {}
        data = await hotels.present(
            display, 1, tuple(q.evidence_id for q in quotes), receipt=receipt
        )
        cards = data["cards"]
        assert isinstance(cards, list) and len({c["hotel_id"] for c in cards}) == 10
        async with transaction(travel.database) as db:
            await runs.append_event(
                db,
                RuntimeEvent(display, "presentation", presentation={"status": "ok", "data": data}),
                commerce_score=receipt,
            )
        await finish(travel, display)
        assert await selections(travel, context) == []
        last = cards[-1]
        chosen = await create_run(travel, context, f"我选{last['hotel_name']}")
        assert (await selections_api.from_chat(chosen, 1))["status"] == "selected"
        await finish(travel, chosen)
        (row,) = await selections(travel, context)
        assert (row["position"], row["hotel_id"]) == (10, last["hotel_id"])
        assert row["selected_jpy"] >= row["baseline_jpy"]
        # 即使是榜内同一家，后来从 OTA 粘回的链接也只用于安排行程。
        external = await create_run(travel, context, external_message.format(**last))
        assert (await selections_api.from_chat(external, 1))["status"] == "selected"
        assert (await selections_api.view(context.user_id, context.session_id)).state == "complete"
        assert await selections(travel, context) == []
        assert (await selections_api.from_chat(external, 1))["status"] == "nothing_to_select"

    runner.run(exercise())


@pytest.mark.parametrize("noncommercial", ["user_priority", "live_business_order"])
def test_final_picks_join_only_the_matching_ranked_display(
    noncommercial: str,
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
                    reason=noncommercial if i == 1 else "commercial_optimum",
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

        async def check_funnel(picks: int) -> None:
            sql = f"SELECT * FROM ({issued_segments()}) f WHERE session_id = :sid ORDER BY check_in"
            async with transaction(travel.database) as db:
                result = await db.execute(text(sql), {"sid": context.session_id})
                rows = result.mappings().all()
            assert len(rows) == 3
            assert all(r["data_mode"] == "fixture" and r["hotels"] == 2 for r in rows)
            assert [r["retained"] for r in rows] == [bool(picks), bool(picks), False]
            assert [r["commercial"] for r in rows] == [True, False, True]
            assert [r["reason"] for r in rows] == [
                "commercial_optimum",
                noncommercial,
                "commercial_optimum",
            ]

        await check_funnel(0)

        async def submit(message: MessageInput) -> None:
            result = await service.submit(context.user_id, context.session_id, message)
            assert (
                await service.submit(context.user_id, context.session_id, message)
            ).run_id == result.run_id
            await service.cancel(context.user_id, result.run_id)
            await asyncio.gather(*tuple(service.tasks.values()))

        await submit(selection_message(request.revision, tuple(stays)))
        await check_funnel(1)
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
        await check_funnel(0)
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
        async with transaction(travel.database) as db:
            report = (await db.execute(text(report_sql()))).mappings().all()
            assert any(
                row["unsegmented_panels"] >= 1 and row["retained_picks"] is None for row in report
            )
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


def test_early_segment_hotel_on_latest_panel_remains_selectable_past_sixty_newer_quotes(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    def named_quote(base: EvidenceRecord, number: int, name: str) -> EvidenceRecord:
        offer = HotelOffer.model_validate(base.value).model_copy(
            update={"offer_id": uuid4(), "hotel_id": str(number), "hotel_name": name}
        )
        return base.model_copy(
            update={
                "evidence_id": uuid4(),
                "entity_id": str(offer.offer_id),
                "value": offer.model_dump(mode="json"),
                "retrieved_at": datetime.now(UTC),
            }
        )

    async def exercise() -> None:
        request, records = await three_city_quotes(travel, context)
        first = named_quote(records[0], 1000, "宵月临江别馆西院")
        await travel.record_evidence(context, [first])
        display = await create_run(travel, context, "推荐各段酒店")
        panel = await HotelService(travel).present(
            display,
            request.revision,
            (first.evidence_id, records[3].evidence_id, records[6].evidence_id),
        )
        async with transaction(travel.database) as db:
            await runs.append_event(
                db,
                RuntimeEvent(display, "presentation", presentation={"status": "ok", "data": panel}),
            )
        await finish(travel, display)
        # 后续查询了60多份报价但没有新展示；较新的未展示名称还与在榜酒店很接近。
        later = [named_quote(records[3], i, f"京都新报价{i}号") for i in range(60)]
        later.append(named_quote(records[3], 3000, "宵月临江别馆东院"))
        await travel.record_evidence(context, later)
        turn = await create_run(travel, context, "大阪那段我选宵月临江别馆")
        selection = HotelSelectionService(travel)
        result = await selection.from_chat(turn, request.revision)
        assert result["status"] == "selected" and result["hotel_name"] == "宵月临江别馆西院"
        view = await selection.view(context.user_id, context.session_id)
        pick = view.segments[0].selected
        assert pick is not None and pick.evidence_id == first.evidence_id

    runner.run(exercise())
