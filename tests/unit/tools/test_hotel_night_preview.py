"""只替换传输层，用真实乐天适配器核对单晚边界、资格和只读行为。"""

from datetime import date
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from backend.adapters.live_data import LiveData
from backend.adapters.rakuten import Rakuten
from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.external_data import GeoPoint
from backend.domain.travel_request import LodgingBudget, TravelRequest
from backend.services.travel import TravelService
from backend.tools.execution import execute_observed
from backend.tools.travel import DEFINITIONS, HotelCandidatePool, TravelToolExecutor

TOOL = next(t for t in DEFINITIONS if t.name == "search_hotel_offers")
ARGS = {"expected_revision": 3, "segment_arrive": "2027-02-08", "preview_night": "2027-02-14"}


def conditions() -> TravelRequest:
    return TravelRequest.model_validate(
        {
            "revision": 3,
            "city": "东京",
            "start_date": "2027-02-02",
            "end_date": "2027-02-15",
            "segments": [
                {"city": "东京", "arrive": "2027-02-02", "depart": "2027-02-08"},
                {
                    "city": "大阪",
                    "arrive": "2027-02-08",
                    "depart": "2027-02-15",
                    "hotel_search_location": "难波",
                },
            ],
            "adults": 2,
            "rooms": 1,
            "child_ages": [],
            "hard_constraints": ["住宿：独立房间", "房型：禁烟", "床型：无要求"],
            "lodging_budget": {
                "basis": "per_room_night",
                "amount": {"upper": "30000"},
                "currency": "JPY",
            },
        }
    )


def response(amount: int, room: str, stay: str) -> dict[str, object]:
    return {
        "pagingInfo": {"recordCount": 95},
        "hotels": [
            {
                "hotelBasicInfo": {"hotelNo": 41, "hotelName": "合成甲旅馆"},
                "roomInfo": [
                    {
                        "roomBasicInfo": {
                            "roomClass": "room",
                            "roomName": room,
                            "planId": 7,
                            "reserveUrl": "https://example.org/unused",
                        }
                    },
                    {"dailyCharge": {"stayDate": stay, "rakutenCharge": amount, "chargeFlag": 0}},
                ],
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "amount,room,day,found",
    [
        (15000, "禁烟双床房", "2027-02-14", True),
        (15001, "禁烟双床房", "2027-02-14", False),
        (13000, "标准间", "2027-02-14", False),
        (13000, "吸烟双床房", "2027-02-14", False),
        (13000, "禁烟双床房", "2027-02-13", False),
    ],
)
async def test_preview_never_makes_a_selectable_offer(
    monkeypatch: pytest.MonkeyPatch,
    amount: int,
    room: str,
    day: str,
    found: bool,
) -> None:
    send = AsyncMock(return_value=response(amount, room, day))
    monkeypatch.setattr("backend.adapters.rakuten.request_json", send)
    usage = Mock(default_profile=True, run_caps={"rakuten": 7}, run_limits=True, used={})
    rakuten = Rakuten("", "", "", "", Mock(), usage)
    google = Mock(geocode=AsyncMock(return_value=GeoPoint(name="难波", latitude=34, longitude=135)))
    travel = Mock(spec=TravelService)
    travel.live = LiveData(google, rakuten, usage, Mock(), {})
    travel.read_request = AsyncMock(return_value=conditions())
    executor = TravelToolExecutor(travel)
    key = (3, date(2027, 2, 8))
    pool = HotelCandidatePool({uuid4(): uuid4()}, True)
    executor.hotel_candidates[key] = pool
    events: list[RuntimeEvent] = []
    result = await execute_observed(
        executor, RunContext(uuid4()), TOOL.name, dict(ARGS), events.append, definition=TOOL
    )
    assert result.code is None and result.empty is not found
    send.assert_awaited_once()
    assert send.await_args is not None
    params = send.await_args.kwargs["params"]
    assert (params["checkinDate"], params["checkoutDate"]) == ("2027-02-14", "2027-02-15")
    assert (params["adultNum"], params["roomNum"], params["squeezeCondition"]) == (2, 1, "kinen")
    assert usage.run_caps == {"rakuten": 7}
    google.geocode.assert_awaited_once_with("难波")
    assert result.data["preview_only"] is True and result.data["selectable"] is False
    assert result.data["check_in"] == "2027-02-14" and result.data["check_out"] == "2027-02-15"
    assert not result.evidence_ids
    assert (
        not {"offer_id", "evidence_id", "booking_url", "hotel_id", "rate_id", "choice", "offers"}
        & result.data.keys()
    )
    quotes = result.data["quotes"]
    assert isinstance(quotes, list) and len(quotes) == int(found)
    if found:
        assert quotes[0]["total_jpy"] == "30000"
        assert set(quotes[0]) == {"hotel_name", "room_type", "total_jpy", "quoted_at", "expires_at"}
    assert executor.hotel_candidates == {key: pool}
    travel.record_evidence.assert_not_called()
    travel.complete_conversation_task.assert_not_called()
    assert [e.kind for e in events] == ["tool_started", "tool_finished"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arrival,night,hotel_id",
    [
        (None, "2027-02-14", None),
        ("2027-02-14", "2027-02-14", None),
        ("2027-02-08", "2027-02-07", None),
        ("2027-02-08", "2027-02-15", None),
        ("2027-02-08", "2027-02-14", "999"),
    ],
)
async def test_window_is_checked_before_any_supplier(
    arrival: str | None,
    night: str,
    hotel_id: str | None,
) -> None:
    travel = Mock(spec=TravelService)
    travel.read_request = AsyncMock(return_value=conditions())
    travel.live = Mock(data_mode="live")
    events: list[RuntimeEvent] = []
    args: dict[str, object] = {
        "expected_revision": 3,
        "segment_arrive": arrival,
        "preview_night": night,
        "hotel_id": hotel_id,
    }
    result = await execute_observed(
        TravelToolExecutor(travel),
        RunContext(uuid4()),
        TOOL.name,
        args,
        events.append,
        definition=TOOL,
    )
    assert result.code == "validation"
    travel.live.google.geocode.assert_not_called()
    travel.live.rakuten.search_diagnosed.assert_not_called()
    assert not any(e.kind == "presentation" for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_preview_keeps_total_budget_scope_and_rechecks_revision(
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    # 整趟十三晚共十三万，不能把它当成单晚的预算。
    request = conditions().model_copy(
        update={
            "lodging_budget": LodgingBudget.model_validate(
                {"basis": "total", "currency": "JPY", "amount": {"upper": 130000}}
            )
        }
    )
    send = AsyncMock(return_value=response(6000, "禁烟双床房", "2027-02-14"))
    monkeypatch.setattr("backend.adapters.rakuten.request_json", send)
    google = Mock(geocode=AsyncMock(return_value=GeoPoint(name="难波", latitude=34, longitude=135)))
    usage = Mock(default_profile=False, run_limits=False)
    travel = Mock(spec=TravelService)
    travel.live = LiveData(google, Rakuten("", "", "", "", Mock(), usage), usage, Mock(), {})
    travel.read_request = AsyncMock(
        side_effect=[request, request.model_copy(update={"revision": 3 + int(changed)})]
    )
    result = await TravelToolExecutor(travel).execute(RunContext(uuid4()), TOOL.name, dict(ARGS))
    send.assert_awaited_once()
    if changed:
        assert result.code == "conflict" and "quotes" not in result.data
    else:
        assert result.code is None and result.empty and result.data["quotes"] == []
    travel.record_evidence.assert_not_called()
    travel.complete_conversation_task.assert_not_called()


def test_separate_retry_scopes_for_independent_nights() -> None:
    from backend.tools.travel import call_scope

    base: dict[str, object] = {"expected_revision": 2, "segment_arrive": "2027-02-14"}
    tool = "search_hotel_offers"
    first = call_scope(tool, {**base, "preview_night": "2027-02-15"})
    assert first != call_scope(tool, base)
    assert first != call_scope(tool, {**base, "preview_night": "2027-02-19"})
    assert first == call_scope(tool, {**base, "preview_night": "2027-02-15", "limit": 4})
