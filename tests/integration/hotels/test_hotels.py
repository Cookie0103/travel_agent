"""R05：真实数据库中的报价归属、有效期、条件变化和服务端卡片补全。"""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest

from backend.adapters.external_api import ApiUsage
from backend.adapters.google_maps import GoogleMaps
from backend.adapters.live_data import LiveData
from backend.adapters.rakuten import Rakuten
from backend.domain.evidence import evidence_conditions
from backend.domain.execution import RunContext
from backend.domain.hotels import HotelOffer
from backend.domain.travel_request import RequestPatch, segment_request, trip_segments
from backend.persistence.models import EvidenceRow
from backend.services.common import ServiceError, transaction
from backend.services.hotels import HotelService
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from tests.integration.user_turn import start_turn
from tests.unit.adapters.test_external_data import sample

pytestmark = pytest.mark.integration


def test_segmented_queries_and_refresh_preserve_global_request_and_quote_scope(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """R04/R05：真实PG存两段报价；合成HTTP不访问供应商，refresh保留原段。"""
    runner, travel, context = travel_setup
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if "geocode" in request.url.path:
            calls.append(("geocode", request.url.params["address"]))
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {
                            "place_id": "synthetic-city",
                            "address_components": [
                                {"long_name": "日本", "short_name": "JP", "types": ["country"]}
                            ],
                            "geometry": {"location": {"lat": 35, "lng": 135}},
                        }
                    ],
                },
            )
        calls.append(("rakuten", request.url.params["checkinDate"]))
        payload = json.dumps(sample()).replace("2026-11-06", request.url.params["checkinDate"])
        return httpx.Response(200, content=payload)

    async def exercise() -> None:
        changed = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "segments": [
                            {"city": "大阪", "arrive": "2026-11-03", "depart": "2026-11-04"},
                            {
                                "city": "神户",
                                "arrive": "2026-11-04",
                                "depart": "2026-11-05",
                                "hotel_search_location": "神戸駅",
                            },
                            {"city": "京都", "arrive": "2026-11-05", "depart": "2026-11-05"},
                        ]
                    },
                }
            ),
        )
        original = changed.request
        usage = ApiUsage(travel.database, {})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            travel.live = LiveData(
                GoogleMaps("test", http, usage),
                Rakuten("test", "test", "", "", http, usage),
                usage,
                http,
                {},
            )
            executor = TravelToolExecutor(travel)
            missing = await executor.execute(
                context, "search_hotel_offers", {"expected_revision": 2, "limit": 1}
            )
            assert missing.code == "validation" and "segment_arrive" in missing.suggestion
            assert not calls
            hotels = HotelService(travel)
            with pytest.raises(ServiceError) as invalid:
                await hotels.search(context, 2, segment_arrive=date(2026, 11, 2))
            assert invalid.value.status == 422 and not calls
            with pytest.raises(ServiceError) as zero:
                await hotels.search(context, 2, segment_arrive=date(2026, 11, 5))
            assert zero.value.status == 422 and not calls
            first = (await hotels.search(context, 2, limit=1, segment_arrive=date(2026, 11, 3)))[0]
            second_result = await executor.execute(
                context,
                "search_hotel_offers",
                {"expected_revision": 2, "limit": 1, "segment_arrive": "2026-11-04"},
            )
            assert second_result.code is None
            second = (await hotels.known_quotes(context, (UUID(second_result.evidence_ids[0]),)))[0]
            for segment, record in zip(trip_segments(original)[:2], (first, second), strict=True):
                assert record.conditions == evidence_conditions(
                    segment_request(original, segment), "hotel_offer"
                )
                assert record.applicable(original, datetime.now(UTC))
                assert HotelOffer.model_validate(record.value).request.city == segment.city
            refreshed = (await hotels.refresh(context, 2, second.evidence_id))[0]
            assert refreshed.conditions == second.conditions
            assert refreshed.evidence_id != second.evidence_id
            assert await travel.read_request(context) == original
            assert [value for api, value in calls if api == "rakuten"] == [
                "2026-11-03",
                "2026-11-04",
                "2026-11-04",
            ]
            assert [value for api, value in calls if api == "geocode"] == ["大阪", "神戸駅"]
            await travel.resolve_evidence(context, (first.evidence_id, second.evidence_id))
            assert usage.run_caps["rakuten"] == 3 and usage.used["rakuten"] == 3
            before = list(calls)
            with pytest.raises(ServiceError, match="本轮.*上限"):
                await hotels.search(context, 2, limit=1, segment_arrive=date(2026, 11, 3))
            assert calls == before and await travel.read_request(context) == original
            replaced = [segment.model_dump(mode="json") for segment in trip_segments(original)]
            replaced[1]["city"] = "奈良"
            await travel.patch_request(
                context,
                RequestPatch.model_validate(
                    {"expected_revision": 2, "set": {"segments": replaced}}
                ),
            )
            with pytest.raises(ServiceError) as removed:
                await hotels.refresh(context, 3, second.evidence_id)
            assert removed.value.status == 422 and "原报价住宿段" in str(removed.value)
            assert calls == before

    runner.run(exercise())


def test_tools_return_six_cards_and_comparison_cannot_accept_model_prices(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    executor = TravelToolExecutor(travel)

    async def exercise() -> None:
        result = await executor.execute(
            context, "search_hotel_offers", {"expected_revision": 1, "limit": 6}
        )
        assert result.code is None and result.data_mode == "fixture"
        offers = result.data["offers"]
        assert isinstance(offers, list) and len(offers) == 6
        arguments = {
            "component": "hotel_comparison",
            "expected_revision": 1,
            "offer_ids": [o["offer_id"] for o in offers],
        }
        presented = await executor.execute(context, "present_travel_result", arguments)
        assert presented.code is None
        ranked = presented.data["cards"]
        assert isinstance(ranked, list) and len({card["hotel_id"] for card in ranked}) == 6
        assert set(presented.evidence_ids) == set(result.evidence_ids)
        assert all(card["total"] is not None for card in ranked)
        assert set(presented.evidence_ids) == {card["evidence_id"] for card in ranked}
        all_options = await start_turn(travel, context, "比较所有酒店的报价")
        presented = await TravelToolExecutor(travel).execute(
            all_options, "present_travel_result", arguments
        )
        assert presented.evidence_ids == result.evidence_ids
        comparison = presented.data["comparison"]
        assert isinstance(comparison, dict) and comparison["comparable"] is True
        assert comparison["lowest_offer_ids"] == [offers[0]["offer_id"]]
        forged_price = await executor.execute(
            context, "present_travel_result", {**arguments, "total": "1"}
        )
        assert forged_price.code == "validation"
        assert (
            "hotel_comparison" in forged_price.suggestion and "itinerary" in forged_price.suggestion
        )
        duplicate = await executor.execute(
            context,
            "present_travel_result",
            {**arguments, "offer_ids": [offers[0]["offer_id"], offers[0]["offer_id"]]},
        )
        assert duplicate.code == "validation"
        forged_id = await executor.execute(
            context,
            "present_travel_result",
            {**arguments, "offer_ids": [offers[0]["offer_id"], str(uuid4())]},
        )
        assert forged_id.code == "blocked" and not forged_id.data
        valid = await executor.execute(
            context,
            "present_travel_result",
            {**arguments, "offer_ids": [offers[0]["offer_id"], offers[1]["offer_id"]]},
        )
        comparison = valid.data["comparison"]
        assert isinstance(comparison, dict) and comparison["lowest_offer_ids"] == [
            offers[0]["offer_id"]
        ]

    runner.run(exercise())


def test_request_change_rejects_old_cards_and_refresh_uses_new_conditions(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    hotels = HotelService(travel)

    async def exercise() -> None:
        records = await hotels.search(context, 1, limit=1)
        old = HotelOffer.model_validate(records[0].value)
        await travel.patch_request(
            context, RequestPatch.model_validate({"expected_revision": 1, "set": {"rooms": 2}})
        )
        with pytest.raises(ServiceError, match="已失效"):
            await hotels.present(context, 2, (old.offer_id,))
        new_records = await hotels.refresh(context, 2, old.offer_id)
        new = HotelOffer.model_validate(new_records[0].value)
        assert new.offer_id != old.offer_id and new.request.rooms == 2 and new.request.revision == 2
        assert old.total is not None
        assert new.total == old.total * 2
        with pytest.raises(ServiceError, match="不属于"):
            await hotels.refresh(RunContext(uuid4(), context.session_id), 2, old.offer_id)

    runner.run(exercise())


def test_expired_quote_is_readable_only_as_refresh_locator(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    hotels = HotelService(travel)

    async def exercise() -> None:
        record = (await hotels.search(context, 1, limit=1))[0]
        now = datetime.now(UTC)
        old = HotelOffer.model_validate(record.value).model_copy(
            update={
                "quoted_at": now - timedelta(minutes=10),
                "expires_at": now - timedelta(minutes=5),
            }
        )
        stale = record.model_copy(
            update={
                "value": old.model_dump(mode="json"),
                "retrieved_at": old.quoted_at,
                "valid_until": old.expires_at,
            }
        )
        async with transaction(travel.database) as db:
            row = await db.get(EvidenceRow, record.evidence_id)
            assert row is not None
            row.payload = stale.model_dump(mode="json")
        with pytest.raises(ServiceError, match="已失效"):
            await hotels.present(context, 1, (old.offer_id,))
        refreshed = await hotels.refresh(context, 1, old.offer_id)
        assert UUID(refreshed[0].entity_id) != old.offer_id and refreshed[0].valid_until > now

    runner.run(exercise())


def test_missing_children_empty_results_and_unavailable_are_distinct(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, context = travel_setup
    executor = TravelToolExecutor(travel)

    async def exercise() -> None:
        result = await executor.execute(
            context, "search_hotel_offers", {"expected_revision": 1, "hotel_id": "absent"}
        )
        assert result.empty and result.code is None
        await travel.patch_request(
            context, RequestPatch.model_validate({"expected_revision": 1, "clear": ["child_ages"]})
        )
        missing = await executor.execute(context, "search_hotel_offers", {"expected_revision": 2})
        assert missing.code == "validation" and "child_ages" in missing.suggestion
        await travel.patch_request(
            context,
            RequestPatch.model_validate({"expected_revision": 2, "set": {"child_ages": []}}),
        )

        def unavailable() -> None:
            raise OSError("private fixture path must not leak")

        monkeypatch.setattr("backend.services.hotels.load_rates", unavailable)
        failed = await executor.execute(context, "search_hotel_offers", {"expected_revision": 3})
        assert failed.code == "unavailable" and "private" not in failed.suggestion

    runner.run(exercise())


def test_search_four_hotels_keeps_unique_hotel_coverage_and_two_rates(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.providers.hotel_fixture import load_rates

    rates, version = load_rates()
    grouped = tuple(sorted(rates, key=lambda rate: rate.hotel_id))
    monkeypatch.setattr("backend.services.hotels.load_rates", lambda: (grouped, version))
    runner, travel, context = travel_setup

    async def exercise() -> None:
        records = await HotelService(travel).search(context, 1, limit=4)
        offers = [HotelOffer.model_validate(record.value) for record in records]
        ids = [offer.hotel_id for offer in offers]
        assert len(set(ids)) == 4 and len(offers) == 6
        assert max(ids.count(id) for id in ids) == 2
        presented = await HotelService(travel).present(
            context, 1, tuple(offer.offer_id for offer in offers)
        )
        cards = presented["cards"]
        assert isinstance(cards, list) and len({c["hotel_id"] for c in cards}) == 4
        chosen = {card["hotel_id"] for card in cards}
        assert {card["offer_id"] for card in cards} == {
            str(o.offer_id) for o in offers if o.hotel_id in chosen
        }
        all_options = await start_turn(travel, context, "比较所有酒店的报价")
        full = await HotelService(travel).present(all_options, 1, tuple(o.offer_id for o in offers))
        cards = full["cards"]
        assert isinstance(cards, list) and len(cards) == 6
        assert [card["offer_id"] for card in cards] == [str(offer.offer_id) for offer in offers]

    runner.run(exercise())


def test_grouped_comparison_requires_both_disclosures_in_same_stay(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, owner = travel_setup

    async def exercise() -> None:
        context = await start_turn(travel, owner, "请比较一家有合作标记的和一家没有的酒店")
        service = HotelService(travel)
        records = await service.search(context, 1, limit=4)
        ids = tuple(r.evidence_id for r in records)

        async def declare(index: int, partner: bool) -> None:
            async with transaction(travel.database) as db:
                row = await db.get(EvidenceRow, ids[index])
                assert row is not None
                row.display_details = {**(row.display_details or {}), "partner": partner}

        await declare(0, True)
        await declare(1, True)
        partial = await service.present(context, 1, ids)
        comparison = partial["comparison"]
        assert isinstance(partial["cards"], list) and len(partial["cards"]) == 1
        assert isinstance(comparison, dict) and comparison["comparable"] is False
        assert "无合作标记" in str(comparison["reasons"]) and not comparison["lowest_offer_ids"]
        await declare(2, False)
        full = await service.present(context, 1, ids)
        shown = full["cards"]
        assert isinstance(shown, list) and len(shown) == 2
        assert {c["partner"] for c in shown} == {False, True}
        assert isinstance(full["comparison"], dict) and full["comparison"]["comparable"] is True

    runner.run(exercise())
