"""仅用手工排程与合成方向回执检验首尾失败后的中间插入。"""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import RouteEstimate
from eval.evolve.draft_detour import detour
from eval.evolve.draft_recovery import DIRECT, Draft, recover
from eval.evolve.draft_trials import sample
from eval.evolve.walk_world import with_detour
from eval.rules.scenarios import FIRST, _when


@pytest.fixture
def draft() -> Draft:
    source = sample(with_detour(5000)[0], 1).draft
    first, last = source.proposal.items
    assert first.end == _when(FIRST, 645)
    # 10:45 到 13:10 的 145 分钟空档。原路步行 60 分钟，允许多走 30 分钟。
    last = last.model_copy(update={"start": _when(FIRST, 790), "end": _when(FIRST, 835)})
    return replace(source, proposal=source.proposal.model_copy(update={"items": (first, last)}))


class Walk:
    """使用共用的合成路线契约，保留实际查到的两份回执。"""

    def __init__(self, draft: Draft, outbound: int = 55, onward: int = 35) -> None:
        self.quote = sample(with_detour(5000)[0], 1, detour_legs=(outbound, onward)).quote
        self.old = next(r for r in draft.records if r.kind == "route")
        self.receipts: list[EvidenceRecord] = []

    def __call__(self, src: UUID, dst: UUID, departure: datetime) -> EvidenceRecord:
        receipt = self.quote(src, dst, departure)
        assert receipt is not None
        self.receipts.append(receipt)
        return receipt


def test_feedback_moves_only_the_new_visit_and_rechecks_both_directed_legs(draft: Draft) -> None:
    old = recover(draft, lambda *_: None, DIRECT, budget=2)
    assert old.gaps == ("visit",) and old.queries == 2
    fixed = detour(draft, Walk(draft), allow_reroute=True, adaptive=False)
    assert not fixed.accepted and fixed.proposal == draft.proposal and fixed.queries == 1

    walk = Walk(draft)
    result = detour(draft, walk, allow_reroute=True)
    assert result.accepted and not result.gaps and result.queries == len(walk.receipts) == 2
    first, middle, last = result.proposal.items
    assert first == draft.proposal.items[0]
    assert middle.place_evidence_id == draft.slots[0].place_evidence_id
    assert (middle.start, middle.end) == (_when(FIRST, 705), _when(FIRST, 750))
    assert middle.route_evidence_id == walk.receipts[0].evidence_id
    assert last == draft.proposal.items[1].model_copy(
        update={"route_evidence_id": walk.receipts[1].evidence_id}
    )
    assert walk.old.evidence_id not in result.proposal.evidence_ids()
    assert [RouteEstimate.model_validate(r.value).departure for r in walk.receipts] == [
        first.end,
        middle.end,
    ]
    assert {"must_visit", "arrival_boundary", "departure_boundary"} <= {
        c.code for c in result.checks if c.status == "verified"
    }


def test_midpoint_keeps_five_minutes_on_each_side_at_the_walking_limit(draft: Draft) -> None:
    result = detour(draft, Walk(draft, 45, 45), allow_reroute=True, adaptive=False)
    assert result.accepted and result.queries == 2
    assert result.proposal.items[1].start == _when(FIRST, 695)


def test_authorization_and_route_lock_are_independent_of_initial_draft_access(draft: Draft) -> None:
    walk = Walk(draft)
    rejected = (
        detour(draft, walk),
        detour(draft, walk, allow_reroute=json.loads('"false"')),
        detour(draft, walk, allow_reroute=True, route_locked=True),
        detour(draft, walk, allow_reroute=True, route_locked=json.loads("null")),
        detour(replace(draft, authorized=False), walk, allow_reroute=True),
        detour(replace(draft, phase="saved"), walk, allow_reroute=True),
        detour(replace(draft, phase="staged"), walk, allow_reroute=True),
        detour(replace(draft, now=draft.now + timedelta(days=1)), walk, allow_reroute=True),
    )
    assert not walk.receipts
    assert all(not r.accepted and r.queries == 0 and r.proposal == draft.proposal for r in rejected)


@pytest.mark.parametrize("leg", [0, 1, 2], ids=["original", "to_visit", "from_visit"])
@pytest.mark.parametrize(
    "fault",
    [
        "wrong_id",
        "expired",
        "revision",
        "source",
        "transport",
        "reversed",
        "late",
        "cost",
        "unknown_fare",
        "zero_time",
        "conditions",
        "live",
    ],
)
def test_invalid_evidence_stops_before_the_next_query(draft: Draft, leg: int, fault: str) -> None:
    walk = Walk(draft, 15, 20)

    def corrupt(record: EvidenceRecord) -> EvidenceRecord:
        assert isinstance(record.value, dict)
        fields: dict[str, dict[str, object]] = {
            "wrong_id": {"entity_id": "wrong"},
            "expired": {"valid_until": draft.now},
            "revision": {"request_revision": 1},
            "source": {"content_version": None},
            "conditions": {"conditions": {}},
            "live": {"data_mode": "live"},
        }
        route: dict[str, dict[str, object]] = {
            "transport": {"transport": "taxi"},
            "reversed": {
                "from_place_id": record.value["to_place_id"],
                "to_place_id": record.value["from_place_id"],
            },
            "late": {
                "departure": RouteEstimate.model_validate(record.value).departure
                + timedelta(minutes=1)
            },
            "cost": {"fare": 1},
            "unknown_fare": {"fare": None},
            "zero_time": {"minutes": 0},
        }
        changes = fields.get(fault, {})
        if fault in route:
            changes["value"] = record.value | route[fault]
        return record.model_copy(update=changes)

    if leg == 0:
        draft = replace(
            draft, records=tuple(corrupt(r) if r.kind == "route" else r for r in draft.records)
        )

    def altered(src: UUID, dst: UUID, when: datetime) -> EvidenceRecord:
        proof = walk(src, dst, when)
        return corrupt(proof) if len(walk.receipts) == leg else proof

    result = detour(draft, altered, allow_reroute=True)
    assert not result.accepted and result.proposal == draft.proposal
    assert result.queries == len(walk.receipts) == leg


@pytest.mark.parametrize("collision", ["old_route", "new_route", "old_record", "new_record"])
def test_evidence_and_route_ids_are_separately_unique(draft: Draft, collision: str) -> None:
    walk = Walk(draft)

    def changed(src: UUID, dst: UUID, when: datetime) -> EvidenceRecord:
        receipt = walk(src, dst, when)
        if len(walk.receipts) == 1:
            return receipt
        other = walk.old if collision.startswith("old") else walk.receipts[0]
        if collision.endswith("record"):
            return receipt.model_copy(update={"evidence_id": other.evidence_id})
        assert isinstance(receipt.value, dict)
        return receipt.model_copy(
            update={
                "entity_id": other.entity_id,
                "value": dict(receipt.value, route_id=other.entity_id),
            }
        )

    result = detour(draft, changed, allow_reroute=True)
    assert not result.accepted and result.queries == 2 and result.proposal == draft.proposal


@pytest.mark.parametrize(
    "reason", ["revision", "ambiguous", "closed", "unknown", "no_visit", "locked"]
)
def test_no_midday_insert_when_required_place_is_unavailable(draft: Draft, reason: str) -> None:
    target = draft.records[-1]
    assert isinstance(target.value, dict)
    if reason in {"closed", "unknown"}:
        hours = "09:00-11:00,15:00-18:00" if reason == "closed" else None
        target = target.model_copy(update={"value": dict(target.value, opening_hours=hours)})
    elif reason == "revision":
        target = target.model_copy(update={"request_revision": 0})
    draft = replace(draft, records=(*draft.records[:-1], target))
    if reason == "ambiguous":
        draft = replace(
            draft,
            records=(*draft.records, target.model_copy(update={"evidence_id": UUID(int=777)})),
        )
    if reason in {"no_visit", "locked"}:
        constraints = draft.request.hard_constraints
        constraints = constraints[:-1] if reason == "no_visit" else (*constraints, "禁止改变原路线")
        draft = replace(
            draft, request=draft.request.model_copy(update={"hard_constraints": constraints})
        )
    walk = Walk(draft)
    result = detour(draft, walk, allow_reroute=True)
    assert result.proposal == draft.proposal
    assert len(walk.receipts) == result.queries <= int(reason in {"closed", "unknown"})
    if reason != "no_visit":
        assert not result.accepted


def test_walking_limit_and_departure_buffer_are_independent(draft: Draft) -> None:
    first, last = draft.proposal.items
    for when, onward in ((820, 36), (789, 35)):
        end = last.model_copy(update={"start": _when(FIRST, when), "end": _when(FIRST, when + 45)})
        changed = replace(draft, proposal=draft.proposal.model_copy(update={"items": (first, end)}))
        result = detour(changed, Walk(draft, 55, onward), allow_reroute=True)
        assert result.queries == 2 and not result.accepted and result.proposal == changed.proposal


def test_no_penalty_for_waiting_before_a_valid_midpoint(draft: Draft) -> None:
    result = detour(draft, Walk(draft, 10, 20), allow_reroute=True, adaptive=False)
    assert result.accepted and result.proposal.items[1].start == _when(FIRST, 695)


def test_wait_until_the_whole_visit_fits_opening_hours(draft: Draft) -> None:
    site = draft.records[-1]
    assert isinstance(site.value, dict)
    hours = "09:00-11:20,11:30-12:15"
    site = site.model_copy(update={"value": dict(site.value, opening_hours=hours)})
    draft = replace(draft, records=(*draft.records[:-1], site))
    result = detour(draft, Walk(draft, 10, 20), allow_reroute=True)
    assert result.accepted and result.queries == 2
    assert result.proposal.items[1].start == _when(FIRST, 690)


@pytest.mark.parametrize("problem", ["fixed_time", "prelinked", "other_day", "place_source"])
def test_does_not_silently_discard_slot_restrictions_or_place_provenance(
    draft: Draft, problem: str
) -> None:
    slot = draft.slots[0]
    if problem == "place_source":
        target = draft.records[-1].model_copy(update={"source_ref": "other-source"})
        draft = replace(draft, records=(*draft.records[:-1], target))
    else:
        edits: dict[str, dict[str, object]] = {
            "fixed_time": {"note": "必须在原时段入馆"},
            "prelinked": {"route_evidence_id": draft.proposal.items[-1].route_evidence_id},
            "other_day": {
                "start": slot.start + timedelta(days=1),
                "end": slot.end + timedelta(days=1),
            },
        }
        draft = replace(draft, slots=(slot.model_copy(update=edits[problem]),))
    walk = Walk(draft)
    result = detour(draft, walk, allow_reroute=True)
    assert not walk.receipts and not result.accepted and result.proposal == draft.proposal


def test_missing_onward_receipt_cannot_leave_a_partial_insertion(draft: Draft) -> None:
    walk = Walk(draft)

    def missing(src: UUID, dst: UUID, when: datetime) -> EvidenceRecord | None:
        return walk(src, dst, when) if not walk.receipts else None

    result = detour(draft, missing, allow_reroute=True)
    assert result.queries == 2 and not result.accepted and result.proposal == draft.proposal
