"""由已选报价与实际首末活动生成住宿接驳。只有已收录的离线路段可给出分钟数。"""

from collections.abc import Callable
from datetime import datetime, timedelta

from backend.domain.catalog import Place
from backend.domain.evidence import EvidenceRecord
from backend.domain.hotels import HotelOffer
from backend.domain.itinerary import (
    ItineraryProposal,
    RouteEstimate,
    ValidationCheck,
    ValidationReport,
)
from backend.domain.plans import stays_of
from backend.domain.schedule_rules import HOTEL_RETURN_REMINDER, day_items
from backend.domain.travel_request import TravelRequest


def hotel_transfers(
    report: ValidationReport,
    request: TravelRequest,
    proposal: ItineraryProposal,
    evidence: tuple[EvidenceRecord, ...],
    route_estimate: Callable[[str, str, datetime], RouteEstimate] | None = None,
) -> ValidationReport:
    records = {r.evidence_id: r for r in evidence}
    stays = stays_of(proposal, request)
    if not stays:
        return report
    # 行程校验已核对报价归属、日期和时效；尚无实时酒店路线时仍展示具体的待查端点。
    checks = [
        c
        for c in report.checks
        if not (
            c.code == "hotel_return"
            and c.status == "unknown"
            and c.message == HOTEL_RETURN_REMINDER
        )
    ]
    places = {
        r.evidence_id: Place.model_validate(r.value)
        for r in evidence
        if r.kind == "place" and r.status == "verified"
    }
    stops = [places.get(item.place_evidence_id) for item in proposal.items]
    for day, indices in sorted(day_items(proposal, stops, city=request.city).items()):
        for outbound, night, i in (
            (True, day - timedelta(days=1), indices[0]),
            (False, day, indices[-1]),
        ):
            stay = next((s for s in stays if s.check_in <= night < s.check_out), None)
            if not stay:
                continue
            item = proposal.items[i]
            lodging, place = records[stay.hotel_evidence_id], stops[i]
            hotel = (
                HotelOffer.model_validate(lodging.value) if lodging.status == "verified" else None
            )
            hotel_name = hotel.hotel_name if hotel else "所选酒店"
            place_name = place.name if place else "首站" if outbound else "末站"
            hotel_id = (
                "fixture:hotel:" + hotel.hotel_id
                if hotel
                and lodging.provider == "fictional-hotels"
                and lodging.data_mode == "fixture"
                else None
            )
            if (
                hotel_id
                and place
                and place.source.provider == "synthetic"
                and hotel_id == place.place_id
            ):
                continue
            if hotel_name == place_name:
                hotel_name += "（酒店）"
                place_name += "（行程地点）"
            start, end = (hotel_name, place_name) if outbound else (place_name, hotel_name)
            minutes = None
            if hotel_id and place and route_estimate:
                endpoints = (hotel_id, place.place_id) if outbound else (place.place_id, hotel_id)
                minutes = route_estimate(*endpoints, item.start if outbound else item.end).minutes
            label = (
                "离线模拟路线，约 " + str(minutes) + " 分钟"
                if minutes is not None
                else "酒店位置或此段路线待核实"
            )
            checks.append(
                ValidationCheck(
                    subject=f"hotel_transfer:{day}:{'out' if outbound else 'back'}",
                    code="hotel_transfer",
                    status="verified" if minutes is not None else "unknown",
                    message=f"{day} {start} → {end}（{label}）。",
                )
            )
    states = {c.status for c in checks}
    return report.model_copy(
        update={
            "checks": tuple(checks),
            "status": "conflict"
            if "conflict" in states
            else "partial"
            if "unknown" in states
            else "complete",
        }
    )
