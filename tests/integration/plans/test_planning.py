"""R06：真实PostgreSQL证据下的路线/校验工具，归属与版本错误不能降级为通过。"""

import asyncio
from datetime import datetime
from uuid import UUID, uuid4

import pytest

from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal, ProposedItem
from backend.domain.travel_request import RequestPatch
from backend.persistence.catalog import import_catalog
from backend.services.catalog import CatalogService
from backend.services.common import ServiceError, transaction
from backend.services.hotels import HotelService
from backend.services.sessions import DemoLogin, SessionService
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from data.import_catalog import load_snapshot
from tests.support.errors import assert_error

pytestmark = pytest.mark.integration


def test_unknown_and_entity_ids_are_actionable_without_accepting_or_leaking_evidence(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        request = await travel.read_request(context)
        assert request.start_date and request.end_date
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "segments": [
                            {
                                "city": "京都",
                                "arrive": request.start_date.isoformat(),
                                "depart": "2026-11-04",
                            },
                            {
                                "city": "大阪",
                                "arrive": "2026-11-04",
                                "depart": request.end_date.isoformat(),
                            },
                        ]
                    },
                }
            ),
        )
        found = await HotelService(travel).search(context, 2, segment_arrive=request.start_date)
        record = found[0]
        alias, missing = UUID(record.entity_id), uuid4()
        with pytest.raises(ServiceError) as failure:
            await travel.resolve_evidence(context, (alias, missing))
        message = str(failure.value)
        assert failure.value.reason == "evidence_missing"
        assert str(alias) in message and str(missing) in message
        assert str(record.evidence_id) in message and "evidence_id" in message
        assert await travel.resolve_evidence(context, (record.evidence_id,)) == (record,)
        sessions = SessionService(travel.database.engine.url, demo_enabled=True)
        other = await sessions.create_demo_user(DemoLogin(display_name="合成证据隔离"))
        session = await sessions.new_session(other.user_id)
        foreign = RunContext(other.user_id, session.session_id)
        with pytest.raises(ServiceError) as failure:
            await travel.resolve_evidence(foreign, (alias,))
        assert_error(failure, 404, "blocked", "evidence_missing")
        assert str(record.evidence_id) not in str(failure.value)
        assert str(failure.value) == "证据不存在或不属于当前会话"
        current = await travel.read_request(context)
        await travel.patch_request(
            foreign,
            RequestPatch.model_validate(
                {
                    "expected_revision": 0,
                    "set": current.model_dump(exclude={"revision"}, exclude_none=True),
                }
            ),
        )
        with pytest.raises(ServiceError) as failure:
            await travel.resolve_evidence(foreign, (alias,))
        assert_error(failure, 404, "blocked", "evidence_missing")
        assert str(alias) in str(failure.value)
        assert str(record.evidence_id) not in str(failure.value)
        await travel.patch_request(
            context, RequestPatch.model_validate({"expected_revision": 2, "set": {"rooms": 2}})
        )
        with pytest.raises(ServiceError) as failure:
            await travel.resolve_evidence(context, (alias,))
        assert_error(failure, 404, "blocked", "evidence_missing")
        assert str(record.evidence_id) not in str(failure.value)
        await sessions.database.close()

    runner.run(exercise())


async def destinations(
    travel: TravelService, context: RunContext
) -> tuple[EvidenceRecord, EvidenceRecord]:
    async with transaction(travel.database) as db:
        await import_catalog(db, load_snapshot())
    catalog = CatalogService(travel)
    first = await catalog.get(context, "places", "osm:way/57111281")
    second = await catalog.get(context, "places", "osm:way/314446153")
    return first.evidence[0], second.evidence[0]


def proposal(evidence: EvidenceRecord, *, closed: bool = False) -> ItineraryProposal:
    return ItineraryProposal(
        expected_revision=evidence.request_revision,
        items=(
            ProposedItem(
                place_evidence_id=evidence.evidence_id,
                start=datetime.fromisoformat(
                    "2026-11-03T18:00+09:00" if closed else "2026-11-03T10:00+09:00"
                ),
                end=datetime.fromisoformat(
                    "2026-11-03T19:00+09:00" if closed else "2026-11-03T11:00+09:00"
                ),
            ),
        ),
    )


def test_routes_require_confirmed_transport_and_publish_current_party_estimates(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    executor = TravelToolExecutor(travel)

    async def exercise() -> None:
        first, second = await destinations(travel, context)
        args = {
            "expected_revision": 1,
            "legs": [
                {
                    "from_evidence_id": str(first.evidence_id),
                    "to_evidence_id": str(second.evidence_id),
                    "departure": "2026-11-03T11:00+09:00",
                }
            ],
        }
        missing = await executor.execute(context, "estimate_routes", args)
        assert missing.code == "validation" and "交通方式" in missing.suggestion
        await travel.patch_request(
            context,
            RequestPatch.model_validate({"expected_revision": 1, "set": {"transport": "transit"}}),
        )
        first, second = await destinations(travel, context)
        args = {
            "expected_revision": 2,
            "legs": [
                {
                    "from_evidence_id": str(first.evidence_id),
                    "to_evidence_id": str(second.evidence_id),
                    "departure": "2026-11-03T11:00+09:00",
                }
            ],
        }
        result = await executor.execute(context, "estimate_routes", args)
        assert result.code is None and result.data_mode == "fixture"
        routes = result.data["routes"]
        assert (
            isinstance(routes, list)
            and routes[0]["fare"] == "460"
            and routes[0]["confidence"] == "estimate"
        )
        resolved = await travel.resolve_evidence(context, (UUID(result.evidence_ids[0]),))
        assert resolved[0].kind == "route" and resolved[0].request_revision == 2
        legs = args["legs"]
        assert isinstance(legs, list)
        forged = await executor.execute(
            context,
            "estimate_routes",
            {**args, "legs": [{**legs[0], "from_evidence_id": str(uuid4())}]},
        )
        assert forged.code == "blocked" and not forged.data
        wrong_user = TravelToolExecutor(travel)
        other = await wrong_user.execute(
            RunContext(uuid4(), context.session_id),
            "validate_itinerary",
            proposal(first).model_dump(mode="json"),
        )
        assert other.code == "blocked"
        await travel.patch_request(
            context, RequestPatch.model_validate({"expected_revision": 2, "set": {"rooms": 2}})
        )
        stale = await executor.execute(
            context, "validate_itinerary", proposal(first).model_dump(mode="json")
        )
        assert stale.code == "conflict" and not stale.data

    runner.run(exercise())


def test_validator_feedback_limit_and_schema_cannot_be_overridden(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    executor = TravelToolExecutor(travel)

    async def exercise() -> None:
        first, _ = await destinations(travel, context)
        args = proposal(first, closed=True).model_dump(mode="json")
        injected = await executor.execute(
            context, "validate_itinerary", {**args, "status": "complete"}
        )
        assert injected.code == "validation"
        for remaining in (3, 2, 1, 0):
            result = await executor.execute(context, "validate_itinerary", args)
            assert result.code is None and result.data["status"] == "conflict"
            assert result.data["repair_rounds_remaining"] == remaining
        blocked = await executor.execute(
            context, "validate_itinerary", proposal(first).model_dump(mode="json")
        )
        assert blocked.code == "blocked" and not blocked.data
        assert (
            await TravelToolExecutor(travel).execute(
                context, "validate_itinerary", proposal(first).model_dump(mode="json")
            )
        ).data["status"] == "partial"

    runner.run(exercise())


def test_queried_hotel_with_location_can_be_validated_and_location_change_rejects_it(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """P84：真实PG往返后仍用完整Evidence条件，不依赖报价旧投影中的地点。"""
    runner, travel, context = travel_setup
    executor = TravelToolExecutor(travel)

    async def exercise() -> None:
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {"transport": "walk", "hotel_search_location": "京都"},
                }
            ),
        )
        first, _ = await destinations(travel, context)
        hotel = (await HotelService(travel).search(context, 2, limit=1))[0]
        candidate = proposal(first).model_copy(update={"hotel_evidence_id": hotel.evidence_id})
        validated = await executor.execute(
            context, "validate_itinerary", candidate.model_dump(mode="json")
        )
        assert validated.code is None and validated.data["status"] == "partial"
        assert hotel.conditions["hotel_search_location"] == "京都"
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {"expected_revision": 2, "set": {"hotel_search_location": "京都駅"}}
            ),
        )
        stale = await executor.execute(
            context,
            "validate_itinerary",
            candidate.model_copy(update={"expected_revision": 3}).model_dump(mode="json"),
        )
        assert stale.code == "conflict" and "失效" in stale.suggestion

    runner.run(exercise())


def test_route_source_unavailable_returns_safe_error(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        await travel.patch_request(
            context,
            RequestPatch.model_validate({"expected_revision": 1, "set": {"transport": "walk"}}),
        )
        first, second = await destinations(travel, context)

        def unavailable() -> None:
            raise OSError("private filename")

        monkeypatch.setattr("backend.services.planning.load_routes", unavailable)
        result = await TravelToolExecutor(travel).execute(
            context,
            "estimate_routes",
            {
                "expected_revision": 2,
                "legs": [
                    {
                        "from_evidence_id": str(first.evidence_id),
                        "to_evidence_id": str(second.evidence_id),
                        "departure": "2026-11-03T11:00+09:00",
                    }
                ],
            },
        )
        assert result.code == "unavailable" and "private" not in result.suggestion

    runner.run(exercise())


@pytest.mark.parametrize("endpoint", ["validate_itinerary", "stage_plan_change"])
def test_single_city_unknown_reference_identifies_only_its_slot(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], endpoint: str
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        first, second = await destinations(travel, context)
        other = await SessionService(travel.database.engine.url, demo_enabled=True).new_session(
            context.user_id
        )
        foreign, _ = await destinations(travel, RunContext(context.user_id, other.session_id))
        executor = TravelToolExecutor(travel, max_validations=None)
        original = proposal(first).model_dump(mode="json")

        async def attempt(args: dict[str, object]) -> str:
            payload: dict[str, object] = (
                args
                if endpoint == "validate_itinerary"
                else {"change": {"kind": "initial", "proposal": args}}
            )
            result = await executor.execute(context, endpoint, payload)
            assert result.code == "blocked" and "evidence_missing" in result.detail
            return result.suggestion

        for field in (
            "place_evidence_id",
            "route_evidence_id",
            "rain_alternative_place_evidence_id",
        ):
            messages = []
            for ref in (uuid4(), foreign.evidence_id):
                item = {**original["items"][0], field: str(ref)}
                msg = await attempt({**original, "items": [item]})
                assert f"items[0].{field}" in msg and str(ref) not in msg
                assert str(second.evidence_id) not in msg and str(first.evidence_id) not in msg
                messages.append(msg)
            assert messages[0] == messages[1]
        hotel_msg = await attempt({**original, "hotel_evidence_id": str(uuid4())})
        assert "hotel_evidence_id" in hotel_msg and "estimate_routes" not in hotel_msg
        assert "place_evidence_id" not in hotel_msg
        article_id = uuid4()
        item_with_citation = {
            **original["items"][0],
            "interest_citations": [
                {
                    "interest": "摄影",
                    "quote": "杂志里的描述",
                    "article_evidence_id": str(article_id),
                }
            ],
        }
        multi = await attempt({**original, "items": [item_with_citation] * 8})
        assert "items[0].interest_citations[0].article_evidence_id" in multi
        assert "等8处" in multi and "items[4]" not in multi and str(article_id) not in multi
        assert "杂志里的描述" not in multi
        valid = await executor.execute(context, "validate_itinerary", original)
        assert valid.code is None

    runner.run(exercise())
