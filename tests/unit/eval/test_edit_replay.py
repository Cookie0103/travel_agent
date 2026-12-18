"""候选只在离线开发样本内选择，不得读取用户轨迹或改变线上策略。"""

from dataclasses import replace

from eval.evolve.edit_replay import (
    BASELINE,
    TIGHT_FIRST,
    counterexamples,
    evaluate,
    experiment,
    learn,
    replay,
    stress,
)
from eval.evolve.edit_world import Scenario, generate


def test_replay_charges_before_observing_and_preserves_the_unedited_slots() -> None:
    scene = Scenario(1, "京都", (45, 15), ((20, 25), (25, 15)))
    a = replay(scene, BASELINE, 3)
    b = replay(scene, TIGHT_FIRST, 3)
    assert a.outcome == "unresolved" and a.queries == 3
    assert b.outcome == "edited" and b.queries == 3
    assert b.events[0] == "0/out/gap"
    assert replay(scene, BASELINE, 4).outcome == "edited"
    assert replay(scene, TIGHT_FIRST, 0).queries == 0
    for condition in ("locked", "closed", "missing"):
        blocked = replay(replace(scene, fault=condition), TIGHT_FIRST, 3)
        assert blocked.outcome == "abstained"
        if condition != "missing":
            assert blocked.queries == 0


def test_reject_policy_that_loses_an_existing_success() -> None:
    win = Scenario(1, "京都", (45, 15), ((20, 25), (25, 15)))
    loss = replace(win, seed=2, legs=((50, 10), (25, 15)))
    assert learn((win,), 3) != BASELINE
    assert learn((win, loss), 3) == BASELINE
    pair = evaluate((win, loss), TIGHT_FIRST, 3)
    assert pair["wins"] == pair["losses"] == 1
    assert pair["edited"] == 1 and pair["abstained"] == 0


def test_disjoint_reproducible_diagnostics_and_loose_budget_control() -> None:
    dev = generate(0)
    audit = generate(1000)
    assert {s.seed for s in dev}.isdisjoint(s.seed for s in audit)
    stats = evaluate(audit, TIGHT_FIRST, 4)
    assert stats["wins"] == stats["losses"] == 0
    assert stats["abstained"] > 0 and stats["edited"] > 0
    feasible = sum(
        not s.fault and any(a <= s.gaps[0] and b <= s.gaps[1] for a, b in s.legs) for s in audit
    )
    assert stats["edited"] == feasible
    candidate = learn(dev, 3)
    assert evaluate(stress(audit), TIGHT_FIRST, 3)["losses"] > 0
    assert evaluate(counterexamples(), candidate, 3)["losses"] > 0
    report = experiment()
    assert report["decision"] == "keep_baseline"
    assert "boundary" in str(report["regression_groups"])
    assert report == experiment()
