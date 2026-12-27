"""固定 P-353 的旧路网、原路线，检查新方向的独立回执和三份全过的分母。"""

import json
from dataclasses import asdict
from hashlib import sha256

from backend.domain.itinerary import RouteEstimate
from eval.evolve.draft_trials import sample
from eval.evolve.walk_world import development


def test_legacy_walk_world_remains_identical() -> None:
    raw = json.dumps([asdict(c) for c in development()], sort_keys=True)
    assert sha256(raw.encode()).hexdigest() == (
        "89696d3b573765c6455af1c0344e3464c8111d499e4af74807ef2d9a555d8ead"
    )


def test_extra_legs_are_directional_and_cannot_change_the_original() -> None:
    from eval.evolve.walk_world import with_detour

    world, legs = with_detour(5000)
    original = sample(world, 1)
    trial = sample(world, 1, detour_legs=legs)
    assert original.draft == trial.draft
    first, last = trial.draft.proposal.items
    middle = trial.draft.slots[0]
    for source, destination in ((middle, first), (last, middle)):
        args = (source.place_evidence_id, destination.place_evidence_id, source.end)
        assert original.quote(*args) == trial.quote(*args)
    places = {r.evidence_id: r.entity_id for r in trial.draft.records}
    for i, (a, b) in enumerate(((first, middle), (middle, last))):
        proof = trial.quote(a.place_evidence_id, b.place_evidence_id, a.end)
        assert proof is not None
        route = RouteEstimate.model_validate(proof.value)
        assert route.minutes == legs[i]
        assert route.from_place_id == places[a.place_evidence_id]
        assert route.to_place_id == places[b.place_evidence_id]
        assert route.departure == a.end


def test_targets_use_the_integer_denominator() -> None:
    from scripts.devtools.rsi_stability import thresholds

    assert thresholds(532, 584, 900)["at_least_65"] is False
    assert thresholds(532, 585, 900)["at_least_65"]
    assert not thresholds(532, 603, 900)["plus_8pp"]
    assert thresholds(532, 604, 900)["plus_8pp"]
    assert not thresholds(532, 611, 900)["at_least_68"]
    assert thresholds(532, 612, 900)["at_least_68"]


def test_only_failing_schedule_in_a_trip_is_rerouted() -> None:
    from eval.evolve.draft_recovery import DIRECT, recover
    from eval.evolve.walk_world import with_detour
    from scripts.devtools.rsi_stability import evaluate, retry

    world, legs = with_detour(5002)
    assert legs == (68, 21)
    trial = sample(world, 2, detour_legs=legs)
    original = recover(trial.draft, trial.quote, DIRECT, budget=2)
    assert not original.accepted and original.queries == 2
    assert retry(trial, adaptive=True, allowed=False) == (False, 0, None)
    assert retry(trial, adaptive=True) == (True, 2, 5)
    audit = evaluate(range(5002, 5003))
    assert audit["baseline"]["outcomes"] == {"walk-5002": [True, False, True]}
    assert audit["adaptive"]["outcomes"] == {"walk-5002": [True, True, True]}
    assert audit["adaptive"]["queries"] == audit["baseline"]["queries"] + 2


def test_half_authorization_preserves_every_source_and_denominator() -> None:
    from scripts.devtools.rsi_stability import evaluate

    arms = evaluate(range(5000, 5012))
    keys = {f"walk-{seed}" for seed in range(5000, 5012)}
    authorized = set(sorted(keys, key=lambda k: sha256(k.encode()).digest())[:6])
    for row in arms.values():
        assert row["journeys"] == 12 and row["trials"] == 36
        assert set(row["wins"]) == keys
        assert sum(row["by_wins"]) == 12
        assert row["stable"] == row["by_wins"][3]
    for key in keys:
        expected = arms["adaptive" if key in authorized else "baseline"]
        assert arms["half_authorized"]["outcomes"][key] == expected["outcomes"][key]


def test_forged_success_fails_independent_evidence_check() -> None:
    from dataclasses import replace
    from datetime import datetime, timedelta
    from uuid import UUID

    import pytest

    from backend.domain.evidence import EvidenceRecord
    from eval.evolve.draft_detour import detour
    from eval.evolve.walk_world import with_detour
    from scripts.devtools.rsi_stability import verify_insertion

    world, legs = with_detour(5002)
    trial = sample(world, 2, detour_legs=legs)
    records: list[EvidenceRecord] = []

    def quote(src: UUID, dst: UUID, when: datetime) -> EvidenceRecord:
        r = trial.quote(src, dst, when)
        assert r is not None
        records.append(r)
        return r

    result = detour(trial.draft, quote, allow_reroute=True)
    assert result.accepted
    with pytest.raises(ValueError):
        verify_insertion(trial, result, records[::-1])
    incoming, outgoing = records
    assert isinstance(incoming.value, dict)
    for edit in (
        dict(value=incoming.value | {"from_place_id": "wrong"}),
        dict(entity_id="wrong"),
        dict(request_revision=0),
        dict(valid_until=trial.draft.now),
        dict(data_mode="live"),
        dict(evidence_id=outgoing.evidence_id),
    ):
        with pytest.raises(ValueError):
            verify_insertion(trial, result, [incoming.model_copy(update=edit), outgoing])
    a, m, b = result.proposal.items
    for index in range(3):
        items = [a, m, b]
        items[index] = items[index].model_copy(
            update={"end": items[index].end - timedelta(minutes=1)}
        )
        proposal = result.proposal.model_copy(update={"items": tuple(items)})
        with pytest.raises(ValueError):
            verify_insertion(trial, replace(result, proposal=proposal), records)


def test_report_shows_walking_cost_and_remaining_failures() -> None:
    from scripts.devtools.rsi_stability import cohort

    example = cohort(range(5002, 5003), intervals=False)
    assert example["timing"]["walk_delta_median_min"] == 29
    assert example["timing"]["remaining_over_90"] == 0
    assert example["timing"]["other_failures"] == 0
    assert example["improved_drafts"] == 1
