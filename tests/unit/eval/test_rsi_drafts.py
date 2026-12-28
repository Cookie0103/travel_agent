import pytest

from scripts.devtools.rsi_legacy_preflight import delta, diagnostic


def test_hit_delta_records_lost_hits_even_when_successes_rise() -> None:
    stats = delta({"a": 0, "b": 1, "c": 2}, {"a": 0, "b": 0, "c": 3})
    assert stats["pass_at_1_pp"] == 0
    assert stats["pass_at_3_pp"] == -100 / 3
    assert stats["pass_power_3_pp"] == 100 / 3
    assert stats["lost_hits"] == ["b"] and stats["gained_hits"] == []


def test_only_zero_of_three_can_gain_first_hit() -> None:
    replays = {}
    for cid in ("a", "b"):
        for i in range(1, 4):
            covered = ["visit"] if i == 2 else []
            replays[cid, i] = dict(
                failed=[] if cid == "b" and i == 1 else ["visit"],
                direct=covered,
                all_turns=covered,
                turns=[],
                absent_checks=[],
                delivery=dict(base=[], direct=covered, rsi=[]),
            )
    stats = diagnostic(replays)
    assert stats["pass_at_3"]["direct"] == ["a"]
    assert stats["pass_at_3"]["lost"] == ["a"]
    assert not stats["pass_at_3"]["rsi"]
    assert not stats["possible_stable"]


def test_keep_opposite_schedule_flips_with_same_total() -> None:
    from scripts.devtools.rsi_drafts import changes

    result = changes({"t": [True, False, False]}, {"t": [False, True, False]})
    assert result["gained"] == [("t", 2)]
    assert result["lost"] == [("t", 1)]
    assert result["delta"]["pass_at_3_pp"] == 0
    with pytest.raises(ValueError):
        changes({"t": [True, False, False]}, {"a": [True, False, False]})


def test_forged_rates_and_truncated_or_over_budget_drafts_are_rejected() -> None:
    from scripts.devtools.rsi_drafts import check_arm

    row = dict(
        wins={"t": 2},
        outcomes={"t": [True, False, True]},
        queries=3,
        journeys=1,
        trials=3,
        success=2,
        hits=1,
        stable=0,
        pass_at_1=2 / 3,
        pass_at_3=1.0,
        pass_power_3=0.0,
    )
    check_arm(row, {"t"}, 1)
    for edit in (
        dict(queries=4),
        dict(outcomes={"t": [True, True]}),
        dict(outcomes={"t": [1, 1, False]}),
        dict(wins={"t": 3}),
        dict(pass_at_3=0),
        dict(stable=1),
    ):
        with pytest.raises(ValueError):
            check_arm(row | edit, {"t"}, 1)


def test_query_cache_does_not_change_scores_cost_or_route_choices() -> None:
    from eval.evolve.draft_recovery import DIRECT, OFF, WIDEST, prepare, recover
    from eval.evolve.draft_trials import sample
    from eval.evolve.walk_world import development

    for scene in development()[:5]:
        trial = sample(scene, 1)
        cached = prepare(trial.draft, trial.quote)
        for policy, limit in ((WIDEST, 2), (DIRECT, 1), (OFF, 1), (WIDEST, 1), (DIRECT, 2)):
            result = cached(policy, limit)
            assert result == recover(trial.draft, trial.quote, policy, budget=limit)
            assert result.queries == len(result.attempted) <= limit
            original = trial.draft.proposal.items
            if not result.accepted:
                assert result.proposal == trial.draft.proposal
                continue
            by_place = {item.place_evidence_id: item for item in result.proposal.items}
            for item in original:
                updated = by_place[item.place_evidence_id]
                assert (updated.start, updated.end) == (item.start, item.end)
                if item.route_evidence_id:
                    assert updated.route_evidence_id == item.route_evidence_id


def test_audit_separates_historical_baseline_and_same_revision() -> None:
    from scripts.devtools.rsi_legacy_preflight import experiment

    full = experiment(verify_local=False)
    pair = full["measured_previous_policies"]["P-339"]
    assert pair["pass_at_1_pp"] == 200 / 54
    assert pair["pass_at_3_pp"] == 100 / 18
    assert pair["pass_power_3_pp"] == 0
    assert pair["gained_hits"] == ["biz-long-026", "biz-plan-019"]
    assert pair["lost_hits"] == ["biz-hotel-032"]
    historical = full["historical_systems"]["P-339"]
    assert historical["pass_at_1_pp"] == 0
    assert historical["pass_power_3_pp"] == -100 / 18


def test_published_trial_requires_real_route_time_not_a_distance_guess() -> None:
    from datetime import datetime
    from uuid import UUID

    from backend.domain.evidence import EvidenceRecord
    from backend.domain.itinerary import RouteEstimate
    from eval.evolve.draft_recovery import DIRECT, recover
    from eval.evolve.draft_trials import sample
    from eval.evolve.walk_world import development

    scene = next(c for c in development() if c.scene.seed == 5901)
    trial = sample(scene, 3)
    times = []

    def route(src: UUID, dst: UUID, departure: datetime) -> EvidenceRecord:
        record = trial.quote(src, dst, departure)
        assert record is not None
        times.append(RouteEstimate.model_validate(record.value).minutes)
        return record

    first = recover(trial.draft, route, DIRECT, budget=1)
    assert not first.accepted and times == [28]
    times.clear()
    retried = recover(trial.draft, route, DIRECT, budget=2)
    assert times == [28, 19] and retried.accepted
    assert retried.proposal.items[:-1] == trial.draft.proposal.items
    assert {"arrival_boundary", "departure_boundary", "must_visit"} <= {
        c.code for c in retried.checks if c.status == "verified"
    }


def test_small_complete_draft_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    from eval.evolve import draft_trials
    from eval.evolve.walk_world import development
    from scripts.devtools import rsi_drafts

    worlds = development()[:8]
    monkeypatch.setattr(draft_trials, "development", lambda: worlds)
    monkeypatch.setattr(rsi_drafts, "development", lambda: worlds)
    result = rsi_drafts.audit_drafts()
    assert result["decision"] == "offline_only"
    for split in ("reflection", "validation"):
        group = result[split]
        assert group["arms"]["off"]["success"] == 0
        assert group["arms"]["direct"]["trials"] == 12
        assert not group["extra_query"]["lost"]
        assert not group["proposed_two_queries"]["lost"]
        assert not group["proposed_two_queries"]["gained"]
