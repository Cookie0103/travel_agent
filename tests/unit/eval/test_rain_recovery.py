"""用开发区合成地点和原校验器检查雨备修复，不读历史结果或验证题。"""

from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from backend.domain.catalog import Place
from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import ItineraryProposal, ProposedItem
from backend.domain.session_preferences import SessionDefaults
from backend.domain.travel_request import TravelRequest, same_city
from backend.services.planning import ValidationConditions
from eval.evolve.draft_examples import NOW, _record, catalog
from eval.evolve.rain_recovery import local_search, recover
from eval.v3.stage_replay import CheckedStage, StageState


def _place(kind: str) -> Place:
    return next(
        p
        for p in catalog().values()
        if same_city(p.city, "福冈") and p.category == kind and not p.reservation_required
    )


def _stage(*, days: int = 1, probability: int | None = 90, required: bool = False) -> CheckedStage:
    req = TravelRequest(
        city="福冈",
        adults=2,
        revision=3,
        start_date=NOW.date(),
        end_date=(NOW + timedelta(days=days - 1)).date(),
        hard_constraints=("雨天必须准备室内备选",) if required else (),
    )
    records = []
    items = []
    weather = {}
    for i, kind in enumerate(("park", "garden", "shrine")[:days]):
        when = NOW + timedelta(days=i, hours=3 * i)
        ref = _record(req, uuid4(), _place(kind))
        records.append(ref)
        items.append(
            ProposedItem(
                place_evidence_id=ref.evidence_id,
                start=when,
                end=when + timedelta(hours=1),
                note="保留原活动",
            )
        )
        weather[("福岡", when.date())] = probability
    state = StageState(
        req,
        ItineraryProposal(expected_revision=3, items=tuple(items)),
        tuple(records),
        ValidationConditions(SessionDefaults({}), (), weather),
        NOW,
    )
    return CheckedStage(state, state.replay())


def _backup(stage: CheckedStage, kind: str = "museum", **updates: object) -> EvidenceRecord:
    place = _place(kind).model_copy(update=updates)
    return _record(stage.state.request, uuid4(), place)


def test_authorization_must_be_explicit_and_forecast_actionable() -> None:
    s = _stage(required=True)
    assert recover(s, (_backup(s),)).stage is s
    assert recover(s, (_backup(s),), authorized="false").stage is s  # type: ignore[arg-type]
    assert not recover(s).needs
    for p in (None, 0, 59):
        unknown = _stage(probability=p)
        r = recover(unknown, (_backup(unknown),), authorized=True)
        assert r.stage is unknown and not r.needs and not r.changed
    forged = replace(s, report=_stage(probability=0).report)
    assert recover(forged, (_backup(s),), authorized=True).stage is forged


@pytest.mark.parametrize("required", [True, False])
def test_search_only_when_needed_and_replay_the_original_contract(required: bool) -> None:
    stage = _stage(required=required)
    before = stage.state.proposal
    r = recover(stage, authorized=True)
    assert r.stage is stage
    (need,) = r.needs
    assert (need.index, need.city, need.start, need.end) == (
        0,
        "福冈",
        NOW,
        NOW + timedelta(hours=1),
    )
    assert stage.state.records[0].entity_id in need.excluded
    records = local_search(stage, r.needs)
    assert records and records == local_search(stage, r.needs)
    assert all(
        x.request_revision == 3
        and x.applicable(stage.state.request, NOW)
        and x.data_mode == "synthetic"
        for x in records
    )
    filled = recover(stage, records, authorized=True)
    assert filled.changed == (0,) and not filled.needs
    assert filled.stage.verify().known_cost == stage.report.known_cost
    assert all(
        c.status == "verified" for c in filled.stage.report.checks if c.code.startswith("rain_plan")
    )
    (new,) = filled.stage.state.proposal.items
    assert new.model_copy(update={"rain_alternative_place_evidence_id": None}) == before.items[0]
    assert len(filled.stage.state.records) == 2
    assert before.items[0].rain_alternative_place_evidence_id is None
    assert recover(filled.stage, records, authorized=True).stage is filled.stage


def test_match_simultaneously_preserving_scarce_time_window_and_no_reuse() -> None:
    s = _stage(days=3)
    all_day = _backup(s, opening_hours="24/7")
    morning = _backup(s, "art_gallery", opening_hours="Mo-Su 09:00-10:00")
    midday = _backup(s, "aquarium", opening_hours="Mo-Su 12:00-13:00")
    r = recover(s, (all_day, morning, midday), authorized=True)
    assert r.changed == (0, 1, 2)
    assert [i.rain_alternative_place_evidence_id for i in r.stage.state.proposal.items] == [
        morning.evidence_id,
        midday.evidence_id,
        all_day.evidence_id,
    ]
    partial = recover(
        s, (all_day, morning, all_day.model_copy(update={"evidence_id": uuid4()})), authorized=True
    )
    assert len(partial.changed) == 2 and len(partial.needs) == 1
    assert set(partial.changed).isdisjoint(n.index for n in partial.needs)
    assert all_day.entity_id in partial.needs[0].excluded
    assert partial.stage.verify() == partial.stage.report


def test_invalid_evidence_does_not_supply_an_alternative() -> None:
    s = _stage()
    good = _backup(s)
    changes: tuple[dict[str, object], ...] = (
        {"request_revision": 2},
        {"valid_until": NOW},
        {"entity_id": "other"},
        {"source_ref": "changed"},
        {"conditions": {}},
        {"data_mode": "live"},
        {"evidence_id": s.state.records[0].evidence_id},
    )
    unsafe = [
        _backup(s, city="京都"),
        _backup(s, indoor=False),
        _backup(s, indoor=None),
        _backup(s, category="restaurant"),
        _backup(s, opening_hours=None),
        _backup(s, opening_hours="Mo-Su 09:00-09:40"),
        _backup(s, reservation_required=True),
        *(good.model_copy(update=change) for change in changes),
    ]
    for record in unsafe:
        result = recover(s, (record,), authorized=True)
        assert result.stage is s and not result.changed and len(result.needs) == 1


def test_replace_only_invalid_duplicate_keep_verified_alternative() -> None:
    s = _stage(days=2)
    a, b = s.state.proposal.items
    good = _backup(s)
    first = a.model_copy(update={"rain_alternative_place_evidence_id": good.evidence_id})
    second = b.model_copy(update={"rain_alternative_place_evidence_id": good.evidence_id})
    state = replace(
        s.state,
        proposal=s.state.proposal.model_copy(update={"items": (first, second)}),
        records=(*s.state.records, good),
    )
    checked = CheckedStage(state, state.replay())
    copy = good.model_copy(update={"evidence_id": uuid4()})
    assert not recover(checked, (copy,), authorized=True).changed
    fixed = recover(checked, (copy, _backup(s, "aquarium")), authorized=True)
    assert fixed.changed == (1,) and fixed.stage.state.proposal.items[0] == first
    assert not fixed.needs and fixed.stage.verify() == fixed.stage.report


def test_one_evidence_id_cannot_denote_two_places_or_two_versions() -> None:
    stage = _stage()
    original = _backup(stage)
    another = _backup(stage, "aquarium").model_copy(update={"evidence_id": original.evidence_id})
    for records in ((original, another), (another, original)):
        assert recover(stage, records, authorized=True).stage is stage
    closed = _backup(stage, opening_hours="Mo-Su 17:00-18:00")
    for records in ((original, closed), (closed, original)):
        assert recover(stage, records, authorized=True).stage is stage


def test_cannot_relabel_a_planned_place_to_use_as_its_own_backup() -> None:
    stage = _stage()
    planned = Place.model_validate(stage.state.records[0].value)
    alias = _backup(stage, aliases=(planned.name,))
    assert recover(stage, (alias,), authorized=True).stage is stage


def test_search_rejects_unrelated_city_or_times() -> None:
    stage = _stage()
    (need,) = recover(stage, authorized=True).needs
    assert local_search(stage, ()) == ()
    for changed in (replace(need, city="京都"), replace(need, end=need.end + timedelta(hours=1))):
        with pytest.raises(ValueError):
            local_search(stage, (changed,))


def test_absent_forecast_stays_unverified_after_other_backup_is_filled() -> None:
    source = _stage(days=2, required=True)
    weather = {("福岡", NOW.date()): 90, ("福岡", (NOW + timedelta(days=1)).date()): None}
    state = replace(source.state, conditions=replace(source.state.conditions, weather=weather))
    stage = CheckedStage(state, state.replay())
    result = recover(stage, (_backup(stage, opening_hours="24/7"),), authorized=True)
    assert result.changed == (0,) and result.needs == ()
    assert result.reason == "unverified_rain"
    assert [c.status for c in result.stage.verify().checks if c.code == "rain_plan_required"] == [
        "verified",
        "unknown",
    ]
    again = recover(result.stage, authorized=True)
    assert again.reason == "unverified_rain" and not again.needs


def test_conflicting_aliases_cannot_be_resolved_by_candidate_order() -> None:
    stage = _stage()
    closed = _backup(stage, opening_hours="Mo-Su 18:00-20:00")
    other = _backup(stage, "aquarium", aliases=(_place("museum").name,), opening_hours="24/7")
    for records in ((closed, other), (other, closed)):
        r = recover(stage, records, authorized=True)
        assert r.stage is stage and len(r.needs) == 1


def test_new_supply_is_assigned_on_original_input_after_initial_lookup() -> None:
    stage = _stage(days=2)
    shared = _backup(stage, opening_hours="24/7")
    later = _backup(stage, "art_gallery", opening_hours="Mo-Su 09:00-10:00")
    first = recover(stage, (shared,), authorized=True)
    assert first.changed == (0,) and first.needs[0].index == 1
    joint = recover(stage, (shared, later), authorized=True)
    assert joint.changed == (0, 1)
    assert [i.rain_alternative_place_evidence_id for i in joint.stage.state.proposal.items] == [
        later.evidence_id,
        shared.evidence_id,
    ]
