"""首次暂存前补进缺失的整天，使用真实校验。"""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from backend.domain.catalog import Place
from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import RouteEstimate
from eval.evolve.draft_completion import FIXED, OFF, complete
from eval.evolve.draft_examples import _run, catalog, fit, sample
from eval.evolve.draft_trials import Trial
from eval.rules.scenarios import Trip


def _fixture(mode: str = "walk") -> Trial:
    req = Trip(city="大阪", transport=mode, hard_constraints=("必去：大阪城",)).request
    trial = sample(req, catalog())
    assert trial is not None
    return trial


def test_authorized_pair_fills_middle_day_and_visit_without_replacing_original() -> None:
    trial = _fixture()
    draft = trial.draft
    original = complete(draft, OFF, quote=trial.quote)
    assert not original.accepted and original.queries == 0
    assert set(original.gaps) == {"visit", "missing_stops"}
    result = complete(draft, FIXED, quote=trial.quote)
    assert result.accepted and result.queries == 1
    assert result.proposal.items[0] == draft.proposal.items[0]
    assert len(result.proposal.items) == 3
    assert any(c.code == "must_visit" and c.status == "verified" for c in result.checks)
    assert not result.proposal.items[1].route_evidence_id
    assert result.proposal.items[2].route_evidence_id


@pytest.mark.parametrize(
    "change",
    [{"authorized": False}, {"authorized": "false"}, {"phase": "saved"}, {"phase": "staged"}],
)
def test_no_permission_means_no_mutation_or_lookups(change: dict[str, str | bool]) -> None:
    trial = _fixture()
    draft = replace(trial.draft)
    for field, value in change.items():
        object.__setattr__(draft, field, value)
    result = complete(draft, FIXED, quote=trial.quote)
    assert not result.accepted and result.proposal == draft.proposal and result.queries == 0


def test_missing_transit_fare_is_not_free() -> None:
    trial = _fixture("transit")
    result = complete(trial.draft, FIXED, quote=trial.quote)
    assert not result.accepted and "route_fare" in result.gaps
    assert result.queries == 1 and result.proposal == trial.draft.proposal


def test_expired_or_doubled_evidence_is_rejected_without_query() -> None:
    trial = _fixture()
    for draft in (
        replace(trial.draft, now=trial.draft.now + timedelta(days=2)),
        replace(trial.draft, records=trial.draft.records * 2),
    ):
        result = complete(draft, FIXED, quote=trial.quote)
        assert not result.accepted and not result.queries


@pytest.mark.parametrize(
    "bad",
    ["scope", "id", "expires", "transport", "departure", "fare", "source", "version", "endpoints"],
)
def test_failed_route_is_never_inserted(bad: str) -> None:
    trial = _fixture()

    def quote(a: UUID, b: UUID, at: datetime) -> EvidenceRecord:
        rec = trial.quote(a, b, at)
        assert rec is not None
        route = RouteEstimate.model_validate(rec.value)
        changes: dict[str, dict[str, object]] = {
            "scope": {"conditions": {}},
            "id": {"entity_id": "bad"},
            "expires": {"valid_until": trial.draft.now},
            "source": {"source_ref": "untrusted"},
            "version": {"request_revision": trial.draft.request.revision + 1},
        }
        if bad in changes:
            return rec.model_copy(update=changes[bad])
        fields: dict[str, dict[str, object]] = {
            "transport": {"transport": "taxi"},
            "departure": {"departure": at + timedelta(minutes=1)},
            "fare": {"fare": Decimal(5)},
            "endpoints": {
                "from_place_id": route.to_place_id,
                "to_place_id": route.from_place_id,
            },
        }
        altered = route.model_copy(update=fields[bad])
        return rec.model_copy(update={"value": altered.model_dump(mode="json")})

    result = complete(trial.draft, FIXED, quote=quote)
    assert not result.accepted and result.queries == 1
    assert result.proposal == trial.draft.proposal


def test_learning_requires_independent_sources_and_can_only_skip_the_missing_fare_mode() -> None:
    trial = _fixture("transit")
    rows = {"x": trial, "y": trial}
    fixed = _run(rows, FIXED)
    one, _ = fit({"x": "same", "y": "same"}, rows, fixed)
    two, _ = fit({"x": "first", "y": "second"}, rows, fixed)
    assert one == FIXED
    assert two.skip_unpriced == {"transit"}
    assert _run(rows, two)["x"].queries == 0
    assert not _run(rows, two)["x"].accepted
    assert _run({"walk": _fixture()}, two)["walk"].accepted


def test_occupied_visit_is_not_duplicated_and_a_valid_plan_requires_no_call() -> None:
    trial = _fixture()
    old = trial.draft
    slot = next(
        s
        for s in old.slots
        if s.start.hour == 10 and s.place_evidence_id != old.proposal.items[0].place_evidence_id
    )
    occupied = old.proposal.model_copy(update={"items": (*old.proposal.items, slot)})
    draft = replace(old, proposal=occupied)
    result = complete(draft, FIXED, quote=trial.quote)
    assert result.accepted and result.queries == 1
    assert len(set(x.place_evidence_id for x in result.proposal.items)) == 3
    later = result.proposal.items[-1]
    receipt = trial.quote(slot.place_evidence_id, later.place_evidence_id, slot.end)
    assert receipt
    replay = complete(
        replace(draft, proposal=result.proposal, records=(*draft.records, receipt)),
        FIXED,
        quote=trial.quote,
    )
    assert replay.accepted and replay.queries == 0 and replay.proposal == result.proposal


def test_mandatory_place_cannot_be_filled_with_an_unrelated_slot() -> None:
    trial = _fixture()
    draft = trial.draft
    records = {r.evidence_id: Place.model_validate(r.value) for r in draft.records}
    draft = replace(
        draft, slots=tuple(s for s in draft.slots if records[s.place_evidence_id].name != "大阪城")
    )
    result = complete(draft, FIXED, quote=trial.quote)
    assert not result.accepted and result.queries == 0 and result.proposal == draft.proposal


@pytest.mark.parametrize(
    "constraint",
    [
        "请勿新增任何景点",
        "第二天留空",
        "别再加地方了",
        "保留空白，全天自由活动",
        "不允许增加景点",
        "别再改动行程",
        "第二天请空出来",
        "节奏：标准，周日请保持原样",
    ],
)
@pytest.mark.parametrize("field", ["hard_constraints", "soft_constraints"])
def test_no_completion_against_explicit_limits(constraint: str, field: str) -> None:
    trial = _fixture()
    old = trial.draft.request
    req = old.model_copy(update={field: (*getattr(old, field), constraint)})
    scenario = sample(req, catalog())
    assert scenario
    draft = scenario.draft
    result = complete(draft, FIXED, quote=scenario.quote)
    assert not result.accepted and result.queries == 0 and result.proposal == draft.proposal


@pytest.mark.parametrize("field", ["source_ref", "provider"])
def test_existing_route_needs_the_same_verified_source(field: str) -> None:
    trial = _fixture()
    draft = trial.draft
    ready = complete(draft, FIXED, quote=trial.quote)
    left, right = ready.proposal.items[-2:]
    route = trial.quote(left.place_evidence_id, right.place_evidence_id, left.end)
    assert route and route.evidence_id == right.route_evidence_id
    bad = route.model_copy(update={field: "untrusted"})
    state = replace(draft, proposal=ready.proposal, records=(*draft.records, bad))
    result = complete(state, FIXED, quote=trial.quote)
    assert not result.accepted and result.queries == 0 and result.proposal == state.proposal
