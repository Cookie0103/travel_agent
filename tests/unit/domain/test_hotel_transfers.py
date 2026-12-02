"""住宿接驳按当地日期和可信端点 ID 识别，不改变已有硬冲突。"""

from decimal import Decimal

from backend.domain.hotels import quote
from backend.domain.itinerary import ItineraryProposal, ValidationCheck, ValidationReport
from backend.providers.hotel_fixture import load_rates
from backend.services.hotel_transfers import hotel_transfers
from tests.unit.domain.test_itinerary import NOW, item, place, record, request


def test_arrival_and_departure_use_local_activity_dates_and_keep_hard_return_conflict() -> None:
    current = request().model_copy(update={"city": "上海"})
    rate = load_rates()[0][0].model_copy(update={"hotel_name": "模拟上海酒店", "city": "上海"})
    offer = quote(rate, current, NOW)
    assert offer
    hotel = record(offer).model_copy(update={"provider": "fictional-hotels"})
    arrival = record(
        place().model_copy(update={"city": "上海", "name": "模拟抵达机场", "category": "airport"})
    )
    departure = record(
        place().model_copy(update={"city": "上海", "name": "模拟离开车站", "category": "station"})
    )
    proposal = ItineraryProposal(
        expected_revision=1,
        items=(
            item(arrival, "2026-11-03T23:20+08:00", "2026-11-03T23:40+08:00"),
            item(departure, "2026-11-05T08:00+08:00", "2026-11-05T08:30+08:00"),
        ),
        hotel_evidence_id=hotel.evidence_id,
    )
    violated = ValidationCheck(
        subject="day:2026-11-03",
        code="hotel_return",
        status="conflict",
        message="已核实晚间回酒店晚于门禁。",
    )
    report = ValidationReport(
        status="conflict", checks=(violated,), known_cost=Decimal(0), estimated_cost=Decimal(0)
    )
    revised = hotel_transfers(report, current, proposal, (hotel, arrival, departure))
    assert revised.status == "conflict" and violated in revised.checks
    lines = [c.message for c in revised.checks if c.code == "hotel_transfer"]
    assert len(lines) == 2
    assert f"2026-11-03 模拟抵达机场 → {offer.hotel_name}" in lines[0]
    assert f"2026-11-05 {offer.hotel_name} → 模拟离开车站" in lines[1]


def test_same_name_site_needs_transfer_and_identical_sourced_property_id_does_not() -> None:
    current = request()
    offer = quote(load_rates()[0][0], current, NOW)
    assert offer
    hotel = record(offer).model_copy(update={"provider": "fictional-hotels"})
    same_name = record(
        place().model_copy(update={"place_id": "fixture:site:homonym", "name": offer.hotel_name})
    )
    hotel_site = record(
        place().model_copy(
            update={
                "place_id": f"fixture:hotel:{offer.hotel_id}",
                "name": "模拟酒店别称",
                "source": place().source.model_copy(update={"provider": "synthetic"}),
            }
        )
    )
    proposal = ItineraryProposal(
        expected_revision=1,
        items=(
            item(same_name),
            item(hotel_site, "2026-11-05T08:00+09:00", "2026-11-05T09:00+09:00"),
        ),
        hotel_evidence_id=hotel.evidence_id,
    )
    report = ValidationReport(
        status="complete", checks=(), known_cost=Decimal(0), estimated_cost=Decimal(0)
    )
    revised = hotel_transfers(report, current, proposal, (hotel, same_name, hotel_site))
    assert len(revised.checks) == 1
    check = revised.checks[0]
    assert check.status == "unknown" and check.subject == "hotel_transfer:2026-11-03:back"
    assert f"{offer.hotel_name}（行程地点） → {offer.hotel_name}（酒店）" in check.message
