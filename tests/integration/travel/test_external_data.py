"""合成HTTP+真实PG验证少量正常/失败及计数事务；不发任何真实API调用。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import URL, text

from backend.adapters.evaluation_faults import evaluation_data
from backend.adapters.external_api import ApiUsage, request_json
from backend.adapters.google_maps import GoogleMaps
from backend.adapters.live_data import LiveData
from backend.adapters.open_meteo import cached_rain, city_forecast, forecast
from backend.adapters.rakuten import Rakuten
from backend.domain.execution import RunContext
from backend.domain.external_data import ExternalDataError, GeoPoint
from backend.domain.travel_request import RequestPatch, TravelRequest, TripSegment, tokyo_today
from backend.persistence.catalog import import_catalog
from backend.persistence.models import EvidenceRow, WeatherForecastRow
from backend.services.catalog import CatalogService
from backend.services.common import ServiceError, transaction
from backend.services.plans import PlanService
from backend.services.travel import TravelService
from backend.tools.search import PlaceSearchInput
from backend.tools.travel import catalog_result
from data.import_catalog import load_snapshot
from eval.core.database import DatabaseEvaluation
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.plans.test_plans import initial_draft
from tests.unit.adapters.test_external_data import sample
from tests.unit.domain.test_hotels import request as hotel_request

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("times", [[], ["2000-01-01"]])
def test_weather_empty_or_wrong_dates_are_not_cached(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], times: list[str]
) -> None:
    runner, travel, _ = travel_setup
    today = tokyo_today() + timedelta(days=2)
    request = TravelRequest(city="合成空天气", start_date=today, end_date=today)
    point = GeoPoint(name="合成空天气", latitude=35, longitude=135)
    payload = {
        "daily": {
            "time": times,
            "weather_code": [0] * len(times),
            "temperature_2m_max": [20] * len(times),
            "temperature_2m_min": [10] * len(times),
            "precipitation_probability_max": [0] * len(times),
        }
    }

    async def exercise() -> None:
        usage = ApiUsage(travel.database, {})
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
        ) as http:
            with pytest.raises(ExternalDataError, match="日期范围"):
                await forecast(http, usage, point, request)
        async with travel.database.sessions.begin() as db:
            assert await db.get(WeatherForecastRow, ("合成空天气", today, today)) is None
            await db.execute(
                text("UPDATE external_api_usage SET calls=calls-1 WHERE api='weather'")
            )

    runner.run(exercise())


def test_weather_cache_survives_new_run_and_expires_after_three_hours(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, _ = travel_setup
    today = tokyo_today() + timedelta(days=1)
    request = TravelRequest(city="京都", start_date=today, end_date=today + timedelta(days=1))
    point = GeoPoint(name="京都", latitude=35, longitude=135)
    payload = {
        "daily": {
            "time": [today.isoformat(), (today + timedelta(days=1)).isoformat()],
            "weather_code": [0, 61],
            "temperature_2m_max": [20, 18],
            "temperature_2m_min": [10, 9],
            "precipitation_probability_max": [0, 70],
        }
    }

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
        ) as http:
            first = ApiUsage(travel.database, {})
            result = await forecast(http, first, point, request)
            second = ApiUsage(travel.database, {})
            assert await forecast(http, second, point, request) == result
            assert first.used == {"weather": 1} and second.used == {}
            async with travel.database.sessions.begin() as db:
                cached = await db.get(WeatherForecastRow, ("京都", today, request.end_date))
                assert cached
                cached.fetched_at -= timedelta(hours=3, seconds=1)
            await forecast(http, second, point, request)
            assert second.used == {"weather": 1}
        # postgres_url 是隔离测试库；还原本测试新增计数，不影响既有配额反例。
        async with travel.database.sessions.begin() as db:
            await db.execute(
                text("UPDATE external_api_usage SET calls=calls-2 WHERE api='weather'")
            )

    runner.run(exercise())


def test_multicity_weather_caches_by_city_and_leaves_out_of_range_dates_unknown(
    postgres_url: URL,
) -> None:
    start = tokyo_today() + timedelta(days=14)
    transfer = start + timedelta(days=1)
    end = start + timedelta(days=3)
    request = TravelRequest(
        city="京都",
        start_date=start,
        end_date=end,
        segments=(
            TripSegment(city="京都", arrive=start, depart=transfer),
            TripSegment(city="大阪", arrive=transfer, depart=end),
        ),
    )

    async def exercise(business: DatabaseEvaluation) -> None:
        database = business.sessions.database
        local = evaluation_data("coverage", database, business.dsn())
        try:
            result = await city_forecast(local, request)
            assert result["status"] == "partial" and local.usage.used["weather"] == 2
            async with transaction(database) as db:
                rain = await cached_rain(db, request, datetime.now(UTC))
            assert rain == {
                ("京都", start): 75,
                ("京都", transfer): 75,
                ("大阪", transfer): 25,
            }
        finally:
            await local.close()

    in_eval_db(postgres_url, exercise)


def test_rakuten_two_night_totals_and_one_refresh_cap(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, _ = travel_setup

    def respond(request: httpx.Request) -> httpx.Response:
        # 同一房型与方案，每晚价格按真实响应的 stayDate 匹配。
        payload = json.dumps(sample()).replace("2026-11-06", request.url.params["checkinDate"])
        return httpx.Response(200, content=payload)

    async def exercise() -> None:
        usage = ApiUsage(travel.database, {})
        original = hotel_request()
        assert original.end_date
        request = original.model_copy(update={"end_date": original.end_date - timedelta(days=1)})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            provider = Rakuten("test", "test", "", "", http, usage)
            point = GeoPoint(name="京都", latitude=35, longitude=135)
            offers = await provider.search(request, point)
            assert offers[0].included_total == 20000
            assert usage.run_caps["rakuten"] == 3 and usage.used == {"rakuten": 2}
            with pytest.raises(ExternalDataError, match="本轮.*上限"):
                await provider.search(request, point)
            assert usage.used == {"rakuten": 3}

    runner.run(exercise())


def test_request_counter_commits_failure_and_blocks_second_request(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, _ = travel_setup

    async def exercise() -> None:
        usage = ApiUsage(travel.database, {"WEATHER_DAILY_CAP": "1"})
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(429))
        ) as http:
            with pytest.raises(ExternalDataError, match="429"):
                await request_json(http, usage, "weather", "GET", "https://example.test")
            with pytest.raises(ExternalDataError, match="上限"):
                await request_json(http, usage, "weather", "GET", "https://example.test")
        async with transaction(travel.database) as db:
            assert (
                await db.scalar(
                    text("SELECT calls FROM external_api_usage WHERE day=:day AND api='weather'"),
                    {"day": datetime.now(UTC).date()},
                )
                == 1
            )

    runner.run(exercise())


def test_timeout_is_safe_and_is_counted(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, _ = travel_setup

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("secret-bearing upstream message", request=request)

    async def exercise() -> None:
        usage = ApiUsage(travel.database, {})
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as http:
            with pytest.raises(ExternalDataError, match="请求超时") as failure:
                await request_json(http, usage, "weather", "GET", "https://example.test")
            assert "secret-bearing" not in str(failure.value)
        assert usage.used == {"weather": 1}

    runner.run(exercise())


def test_places_normal_response_persists_only_ids_and_coordinates(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    def respond(request: httpx.Request) -> httpx.Response:
        if "geocode" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "results": [
                        {
                            "place_id": "city-test",
                            "address_components": [
                                {"long_name": "日本", "short_name": "JP", "types": ["country"]}
                            ],
                            "geometry": {"location": {"lat": 35, "lng": 135}},
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "places": [
                    {
                        "id": "synthetic",
                        "displayName": {"text": "合成景点名称"},
                        "location": {"latitude": 35, "longitude": 135},
                    }
                ]
            },
        )

    async def exercise() -> None:
        usage = ApiUsage(travel.database, {})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            live = LiveData(GoogleMaps("test", http, usage), None, usage, http, {})
            travel.live = live
            async with transaction(travel.database) as db:
                await import_catalog(db, load_snapshot())
            result = await CatalogService(travel).query(
                context, PlaceSearchInput(city="京都", limit=1)
            )
            assert result.rows[0]["name"] == "合成景点名称"
            async with transaction(travel.database) as db:
                stored = await db.get(EvidenceRow, result.evidence[0].evidence_id)
                assert stored and stored.payload["value"] == {
                    "place_id": "gplace:synthetic",
                    "city": "京都",
                }
                assert "合成景点名称" not in str(stored.payload)
            resolved = await travel.resolve_evidence(context, (result.evidence[0].evidence_id,))
            assert resolved[0].value == result.evidence[0].value
            assert usage.used == {"geocode": 1, "places": 1}

    runner.run(exercise())


def test_google_category_is_filtered_before_recommending_and_publishing(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    places = [
        {
            "id": name,
            "displayName": {"text": name},
            "location": {"latitude": 35, "longitude": 135},
            "types": ["tourist_attraction", kind],
        }
        for name, kind in [("temple", "temple"), ("museum-a", "museum"), ("museum-b", "museum")]
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        count = json.loads(request.content)["pageSize"]
        return httpx.Response(200, json={"places": places[:count]})

    async def exercise() -> None:
        async with transaction(travel.database) as db:
            await import_catalog(db, load_snapshot())
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            usage = ApiUsage(travel.database, {})
            google = GoogleMaps("test", http, usage)
            google.points["京都"] = GeoPoint(name="京都", latitude=35, longitude=135)
            travel.live = LiveData(google, None, usage, http, {})
            args = PlaceSearchInput(city="京都", category="museum", limit=2, recommend_count=2)
            result = await CatalogService(travel).query(context, args)
            suggested = catalog_result(result, summary=True, recommend_count=args.recommend_count)
            assert suggested.data["recommended_ranks"] == [1, 2]
            assert [r.entity_id for r in result.evidence] == ["gplace:museum-a", "gplace:museum-b"]
            assert [r["place_id"] for r in result.rows] == [r.entity_id for r in result.evidence]

    runner.run(exercise())


def test_multi_city_google_place_keeps_query_city_across_fresh_run(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    payload = {
        "id": "synthetic-multi-city",
        "displayName": {"text": "合成大阪景点"},
        "location": {"latitude": 34.7, "longitude": 135.5},
    }

    async def exercise() -> None:
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "segments": [
                            {"city": "京都", "arrive": "2026-11-03", "depart": "2026-11-04"},
                            {"city": "大阪", "arrive": "2026-11-04", "depart": "2026-11-05"},
                        ]
                    },
                }
            ),
        )
        original = await travel.read_request(context)
        async with transaction(travel.database) as db:
            await import_catalog(db, load_snapshot())
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"places": [payload]} if request.method == "POST" else payload
                )
            )
        ) as http:
            usage = ApiUsage(travel.database, {})
            google = GoogleMaps("test", http, usage)
            google.points["大阪"] = GeoPoint(name="大阪", latitude=34.7, longitude=135.5)
            travel.live = LiveData(google, None, usage, http, {})
            result = await CatalogService(travel).query(
                context, PlaceSearchInput(city="大阪", limit=1)
            )
            id = result.evidence[0].evidence_id
            async with transaction(travel.database) as db:
                stored = await db.get(EvidenceRow, id)
                assert stored and stored.payload["value"] == {
                    "place_id": "gplace:synthetic-multi-city",
                    "city": "大阪",
                }
                assert "合成大阪景点" not in str(stored.payload)
            # 新worker没有首轮内存事实，必须从PG保留的真实查询城市重取详情。
            travel.live = LiveData(GoogleMaps("test", http, usage), None, usage, http, {})
            resolved = await travel.resolve_evidence(context, (id,))
            assert isinstance(resolved[0].value, dict)
            assert resolved[0].value["city"] == "大阪"
            assert resolved[0].value["name"] == "合成大阪景点"
            assert resolved[0].conditions == {"city": "京都"}
            assert await travel.read_request(context) == original
            assert usage.used == {"places": 2}
            # 模拟另一次换进程。直接查询详情与根据 evidence_id 补全必须归属同一段。
            travel.live = LiveData(GoogleMaps("test", http, usage), None, usage, http, {})
            fresh = await CatalogService(travel).get(
                context, "places", result.evidence[0].entity_id
            )
            assert fresh.rows[0]["city"] == "大阪"
            assert travel.live.google
            cached = travel.live.google.places
            cached[result.evidence[0].entity_id] = cached[result.evidence[0].entity_id].model_copy(
                update={"city": "京都"}
            )
            travel.live.evidence.clear()
            (conflict,) = await travel.resolve_evidence(context, (id,))
            assert conflict.value is None
            with pytest.raises(ServiceError, match="重新检索"):
                await CatalogService(travel).get(context, "places", result.evidence[0].entity_id)
            with pytest.raises(ServiceError, match="重新检索"):
                await CatalogService(travel).get(context, "places", "gplace:never-seen")
            await travel.patch_request(
                context,
                RequestPatch.model_validate(
                    {"expected_revision": original.revision, "clear": ["segments"]}
                ),
            )
            assert not (await travel.read_request(context)).segments
            travel.live = LiveData(GoogleMaps("test", http, usage), None, usage, http, {})
            with pytest.raises(ServiceError, match="重新检索"):
                await CatalogService(travel).get(context, "places", result.evidence[0].entity_id)
            assert usage.used == {"places": 3}

    runner.run(exercise())


def test_calendar_confirmed_plan_and_other_user(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        draft = await initial_draft(travel, context)
        service = PlanService(travel)
        saved = await service.confirm(context.user_id, draft.draft_id)
        content, version = await service.calendar(context.user_id, saved.plan_id)
        assert version == 1 and content.count("BEGIN:VEVENT") == len(saved.content.items)
        assert "DTSTART:20261103" in content and "Z\r\n" in content
        with pytest.raises(ServiceError, match="不存在"):
            await service.calendar(uuid4(), saved.plan_id)

    runner.run(exercise())


def test_exhausted_daily_quota_does_not_retry_199_reservations(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from sqlalchemy import event

    from backend.adapters import external_api

    runner, travel, _ = travel_setup
    engine = travel.database.engine.sync_engine
    writes = 0

    def counter(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        nonlocal writes
        if "INSERT INTO external_api_usage" in statement:
            writes += 1

    async def exercise() -> None:
        fake = Mock(wraps=datetime)
        fake.now.return_value = datetime(2077, 12, 31, 23, 59, tzinfo=UTC)
        monkeypatch.setattr(external_api, "datetime", fake)
        clock = Mock(return_value=100.0)
        monkeypatch.setattr(external_api, "monotonic", clock, raising=False)
        usage = ApiUsage(travel.database, {"GOOGLE_PLACES_DAILY_CAP": "1"}, run_limits=False)
        await usage.consume("places")
        for _ in range(199):
            with pytest.raises(ExternalDataError) as err:
                await usage.consume("places")
            assert err.value.info.kind == "quota_exhausted" and err.value.info.cap_scope == "daily"
        assert writes == 2 and usage.used["places"] == 1
        await usage.consume("routes")
        clock.return_value += 61
        with pytest.raises(ExternalDataError):
            await usage.consume("places")
        assert writes == 4
        usage.daily["places"] = 2
        await usage.consume("places")
        assert usage.used["places"] == 2 and writes == 5
        with pytest.raises(ExternalDataError):
            await usage.consume("places")
        fake.now.return_value += timedelta(minutes=1)
        await usage.consume("places")
        assert writes == 7 and usage.used["places"] == 3

    event.listen(engine, "before_cursor_execute", counter)
    try:
        runner.run(exercise())
    finally:
        event.remove(engine, "before_cursor_execute", counter)
