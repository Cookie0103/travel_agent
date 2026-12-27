"""在相同查询上限内，学习切换时机，不让后验路线结果参与选路。"""

from dataclasses import replace

from eval.evolve.draft_trials import sample
from eval.evolve.route_choice import Observation, bucket, choose, fit
from eval.evolve.walk_world import with_detour


def test_repeated_feedback_and_regression_veto() -> None:
    rows = []
    for i in range(6):
        rows.extend(
            [
                Observation(i, (1, 1), False, True),
                Observation(i, (2, 1), False, True),
                Observation(i, (3, 1), True, False),
            ]
        )
    assert fit(rows) == ((1, 1), (2, 1))
    assert fit(list(reversed(rows))) == fit(rows)
    assert fit(rows[:12]) == ()
    assert (
        fit(
            rows
            + [
                Observation(6, (1, 1), True, False),
                Observation(6, (2, 1), True, False),
                Observation(6, None, True, True),
            ]
        )
        == ()
    )


def test_only_authorized_early_choice() -> None:
    case, legs = with_detour(5000)
    trial = sample(case, 1, detour_legs=legs)
    draft = trial.draft
    key = bucket(draft)
    assert key is not None
    assert not choose(draft, (key,))
    assert not choose(draft, (key,), allow_reroute=True, route_locked=True)
    assert not choose(replace(draft, phase="saved"), (key,), allow_reroute=True)
    assert not choose(replace(draft, authorized=False), (key,), allow_reroute=True)
    assert not choose(draft, (), allow_reroute=True)
    assert choose(draft, (key,), allow_reroute=True)
    assert bucket(sample(case, 1, detour_legs=(10, 15)).draft) == key


def test_triplets_take_priority_over_more_single_successes() -> None:
    rows = []
    for s in range(5):
        rows.extend(
            [
                Observation(s, (2, 2), False, s < 2),
                Observation(s, None, True, True),
                Observation(s, None, True, True),
                Observation(5 + s, (1, 1), False, True),
                Observation(5 + s, None, False, False),
                Observation(5 + s, None, False, False),
            ]
        )
    assert fit(rows) == ((2, 2), (1, 1))


def test_duplicate_sources_cannot_create_support() -> None:
    import pytest

    from scripts.devtools.rsi_routes import DEVELOPMENT, evaluate

    with pytest.raises(ValueError):
        fit([Observation(0, (4, 1), False, True)] * 6)
    with pytest.raises(ValueError):
        evaluate(DEVELOPMENT, (), slow=False)


def test_no_switch_replays_all_drafts_at_equal_cost() -> None:
    from scripts.devtools.rsi_routes import evaluate

    for slow in (False, True):
        pair = evaluate(range(43000, 43004), (), slow=slow)
        assert pair["arms"]["before"] == pair["arms"]["after"]
        assert pair["switched"] == 0
        assert pair["gained"] == pair["lost"] == []
        assert pair["arms"]["before"]["trials"] == 12


def test_frozen_example_switches_only_after_the_fourth_edit() -> None:
    import json

    from eval.evolve.draft_recovery import DIRECT, recover
    from scripts.devtools.rsi_pairs import EVIDENCE
    from scripts.devtools.rsi_stability import retry

    snapshot = json.loads((EVIDENCE / "route-choice.json").read_bytes())
    policy = tuple((a, b) for a, b in snapshot["policy"])
    world, via = with_detour(9100004)
    trial = sample(world, 3, detour_legs=via)
    assert not choose(trial.draft, policy[:3], allow_reroute=True)
    assert choose(trial.draft, policy[:4], allow_reroute=True)
    original = recover(trial.draft, trial.quote, DIRECT, budget=2)
    assert not original.accepted and original.queries == 2
    assert retry(trial, adaptive=True) == (True, 2, 5)
    assert snapshot["blocks"] and snapshot["decision"] == "offline_only"
    for name in ("normal", "slow"):
        part = snapshot[name]
        before, after = part["arms"]["before"], part["arms"]["after"]
        assert len(part["by_round"]) == len(policy) + 1
        assert part["by_round"][0]["stable"] == before["stable"]
        assert part["by_round"][-1]["stable"] == after["stable"]
        assert after["stable"] - before["stable"] == part["gained_stable"] - part["lost_stable"]
        assert after["success"] - before["success"] == len(part["gained"]) - len(part["lost"])
