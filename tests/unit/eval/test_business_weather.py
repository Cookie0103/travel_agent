"""天气偏好按草稿中的同一活动判定。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from backend.domain.catalog import Place, Source
from backend.domain.itinerary import CheckStatus, ValidationCheck, ValidationReport
from backend.domain.plans import PlanContent, PlanDraft, PlanItem
from backend.domain.travel_request import TravelRequest
from eval.v3.cases import Check
from eval.v3.facts import Snapshot
from eval.v3.score import Observation, run_check

NOW = datetime(2026, 11, 9, 23, tzinfo=UTC)
MAIN, ALTERNATIVE = uuid4(), uuid4()
PARK = Place(
    place_id="park",
    name="奈良公園",
    aliases=("Nara Park",),
    city="奈良",
    latitude=34.68,
    longitude=135.85,
    category="park",
    coordinate_kind="node",
    indoor=False,
    source=Source(
        provider="synthetic",
        source_ref="park",
        content_version="1",
        retrieved_at=NOW,
        license="test",
        license_url="test",
        attribution="test",
    ),
    field_sources={},
)
MUSEUM = PARK.model_copy(
    update={
        "place_id": "museum",
        "name": "博物馆",
        "aliases": (),
        "indoor": True,
        "category": "museum",
    }
)
ADAPTER: TypeAdapter[Check] = TypeAdapter(Check)


def snapshot(backup: bool, subject: str = "item:0", status: CheckStatus = "verified") -> Snapshot:
    check = ValidationCheck(subject=subject, status=status, code="rain_plan", message="测试")
    item = PlanItem(
        place_evidence_id=MAIN,
        start=NOW,
        end=NOW + timedelta(hours=1),
        rain_alternative_place_evidence_id=ALTERNATIVE if backup else None,
    )
    draft = PlanDraft(
        plan_id=uuid4(),
        base_version=0,
        request_revision=0,
        content=PlanContent(items=(item,)),
        changes=(),
        hotel_changed=False,
        validation=ValidationReport(
            status="complete" if status == "verified" else "partial",
            checks=(check,),
            known_cost=Decimal(0),
            estimated_cost=Decimal(0),
        ),
        expires_at=NOW + timedelta(hours=2),
    )
    return Snapshot(TravelRequest(city="奈良"), draft, places={MAIN: PARK, ALTERNATIVE: MUSEUM})


def passes(state: Snapshot, backup: str, place: str = "奈良公园", day: str = "2026-11-10") -> bool:
    check = ADAPTER.validate_python(
        dict(type="weather_plan", id="main", place=place, backup=backup, day=day)
    )
    return run_check(check, Observation(final_snapshot=state))[0] == "pass"


@pytest.mark.parametrize(
    "policy,expected", [("optional", True), ("required", True), ("forbidden", False)]
)
def test_rain_alternative_matches_user_choice(policy: str, expected: bool) -> None:
    assert passes(snapshot(True), policy) is expected
    assert passes(snapshot(False), policy) is (policy != "required")


def test_backup_must_match_same_verified_activity() -> None:
    assert not passes(snapshot(True, subject="item:1"), "required")
    assert not passes(snapshot(True, status="unknown"), "required")
    assert not passes(replace(snapshot(True), places={MAIN: PARK}), "required")
    assert passes(snapshot(False, status="unknown"), "forbidden")


def test_only_anchored_primary_visit_on_local_day_counts() -> None:
    state = snapshot(True)
    assert passes(state, "optional", "Nara Park")
    assert not passes(state, "optional", "博物馆")
    assert not passes(state, "optional", "奈良")
    assert not passes(state, "optional", day="2026-11-09")
    assert not passes(replace(state, places={}), "forbidden")
    assert not passes(replace(state, draft=None), "optional")
