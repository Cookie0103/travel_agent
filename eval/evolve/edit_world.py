"""单项换馆的可重放合成世界。其余时段锁定，换馆后的两段路线要有证据。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from random import Random
from uuid import UUID

from backend.domain.catalog import Place, Source
from backend.domain.draft_edits import check_edit_goal, edit_goal
from backend.domain.evidence import EvidenceKind, EvidenceRecord, evidence_conditions
from backend.domain.itinerary import RouteEstimate
from backend.domain.opening_hours import TOKYO
from backend.domain.plans import (
    DraftEditStage,
    PlanContent,
    PlanItem,
    UpdateItem,
    apply_draft_edit,
)
from backend.domain.travel_request import Transport, TravelRequest
from backend.domain.validator import validate_itinerary


@dataclass(frozen=True)
class Scenario:
    seed: int
    city: str
    gaps: tuple[int, int]
    legs: tuple[tuple[int, int], ...]
    fault: str = ""

    def observe(self, candidate: int, direction: int) -> int | None:
        return None if self.fault == "missing" else self.legs[candidate][direction]


def generate(offset: int) -> tuple[Scenario, ...]:
    """每个原例配同一时刻、路线的边界例。两个候选均来自同一次搜索。"""
    scenes = []
    for i in range(120):
        rng = Random(offset + i)
        city = rng.choice(("京都", "東京", "大阪", "札幌", "那覇", "奈良"))
        gaps = (rng.randrange(10, 61, 5), rng.randrange(10, 61, 5))
        legs = tuple((rng.randint(5, 50), rng.randint(5, 50)) for _ in range(2))
        for fault in ("", ("closed", "locked", "missing")[i % 3]):
            scenes.append(Scenario(offset + i, city, gaps, legs, fault))
    return tuple(scenes)


def original(scene: Scenario) -> PlanContent:
    start = datetime(2026, 11, 3, 10, tzinfo=TOKYO) + timedelta(days=scene.seed % 28)
    end = start + timedelta(hours=1)
    before = start - timedelta(minutes=scene.gaps[0])
    after = end + timedelta(minutes=scene.gaps[1])
    return PlanContent(
        items=tuple(
            PlanItem(
                item_id=UUID(int=i),
                locked=i != 2 or scene.fault == "locked",
                place_evidence_id=UUID(int=i),
                start=a,
                end=b,
            )
            for i, (a, b) in enumerate(
                (
                    (before - timedelta(minutes=30), before),
                    (start, end),
                    (after, after + timedelta(hours=1)),
                ),
                1,
            )
        )
    )


def venue(scene: Scenario, ref: UUID, now: datetime) -> Place:
    museum = ref.int > 3
    return Place(
        place_id=f"synthetic:{scene.seed}:{ref.int}",
        name=f"合成地点{ref.int}",
        city=scene.city,
        latitude=0,
        longitude=0,
        coordinate_kind="node",
        field_sources={},
        category="museum" if museum else "park" if ref.int == 2 else "station",
        indoor=museum,
        opening_hours="24/7"
        if ref.int in (1, 3)
        else "13:00-17:00"
        if museum and scene.fault == "closed"
        else "09:00-17:00",
        source=Source(
            provider="synthetic",
            source_ref="offline",
            content_version="1",
            retrieved_at=now,
            license="synthetic",
            license_url="offline",
            attribution="synthetic",
            data_mode="synthetic",
        ),
    )


def verify(
    scene: Scenario,
    before: PlanContent,
    candidate: int,
    observed: dict[int, int],
    transport: Transport = "transit",
    *,
    patch: DraftEditStage | None = None,
    instruction: str = "只把第一天上午换成室内博物馆，其他都别动",
) -> bool:
    """只使用已付出查询代价的结果，实际应用差量并执行产品范围及路线检查。"""
    target = before.items[1]
    now = target.start - timedelta(days=1)
    ref = UUID(int=4 + candidate)
    request = TravelRequest(
        city=scene.city,
        start_date=target.start.date(),
        end_date=target.end.date(),
        revision=1,
        transport=transport,
    )
    change = DraftEditStage(
        kind="draft_edit",
        draft_id=UUID(int=10),
        expected_revision=1,
        operation=UpdateItem(
            op="update",
            item_id=target.item_id,
            item=target.proposed().model_copy(
                update={"place_evidence_id": ref, "route_evidence_id": UUID(int=8)}
            ),
        ),
        next_route_evidence_id=UUID(int=9),
    )
    if patch is not None and patch != change:
        return False
    result = apply_draft_edit(before, patch or change).proposal(1)
    places = {k: venue(scene, k, now) for k in (UUID(int=1), UUID(int=2), UUID(int=3), ref)}
    facts: dict[UUID, EvidenceRecord] = {}

    def record(key: UUID, value: Place | RouteEstimate) -> None:
        kind: EvidenceKind = "place" if isinstance(value, Place) else "route"
        facts[key] = EvidenceRecord(
            evidence_id=key,
            entity_id=value.place_id if isinstance(value, Place) else str(key),
            field_path=kind,
            kind=kind,
            value=value.model_dump(mode="json"),
            conditions=evidence_conditions(request, kind),
            request_revision=1,
            provider="synthetic",
            source_ref="offline",
            content_version="1",
            retrieved_at=now,
            valid_until=now + timedelta(minutes=5),
            data_mode="fixture",
        )

    for key, place in places.items():
        record(key, place)
    for direction in range(2):
        left, right = result.items[direction : direction + 2]
        key = UUID(int=8 + direction)
        record(
            key,
            RouteEstimate(
                route_id=key,
                from_place_id=places[left.place_evidence_id].place_id,
                to_place_id=places[right.place_evidence_id].place_id,
                transport=transport,
                departure=left.end,
                minutes=observed[direction],
                confidence="estimate",
            ),
        )
    report = validate_itinerary(
        request, result, tuple(facts[k] for k in result.evidence_ids()), now
    )
    checks = report.checks
    goal = edit_goal(instruction)
    assert goal is not None
    checked = check_edit_goal(goal, request, before.proposal(1), result, places, checks)
    return (
        checked.status == "verified"
        and report.status != "conflict"
        and sum(c.code == "route_estimate" for c in checks) == 2
    )
