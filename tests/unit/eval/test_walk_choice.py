from eval.evolve.edit_world import Scenario
from eval.evolve.walk_choice import Choice, fit_choice
from eval.evolve.walk_world import WalkCase


def test_swap_needs_user_permission_and_prior_known_coordinates() -> None:
    points = ((35.0, 135.0), (35.001, 135.0), (35.025, 135.0), (35.0005, 135.0))
    rule = Choice(30, 10)
    assert rule.swap((25, 25), points, transport="walk", interchangeable=True)
    assert not rule.swap((25, 25), points, transport="walk")
    assert not rule.swap((25, 25), points, transport="transit", interchangeable=True)
    assert not rule.swap((25, 25), None, transport="walk", interchangeable=True)
    assert not rule.swap(
        (25, 25), (*points[:3], (0.0, 0.0)), transport="walk", interchangeable=True
    )


def test_counterexample_can_retract_a_learned_condition() -> None:
    points = ((35.0, 135.0), (35.013, 135.0), (35.02, 135.0), (35.006, 135.0))
    x = WalkCase(Scenario(1, "京都", (30, 30), ((25, 42), (12, 14))), points)
    y = WalkCase(Scenario(2, "大阪", (30, 30), ((29, 40), (11, 15))), points)
    z = WalkCase(Scenario(3, "奈良", (30, 30), ((28, 25), (25, 32))), points)
    assert fit_choice((x, y)).swap((30, 30), points, transport="walk", interchangeable=True)
    assert fit_choice((x, y, z)) == Choice()
    assert fit_choice((x,)) == Choice()


def test_anchors_also_open_during_early_arrival() -> None:
    from backend.domain.regional_rules import place_opening_state
    from eval.evolve.edit_world import original, venue

    scene = Scenario(8, "京都", (60, 20), ((20, 15), (20, 15)))
    for item in original(scene).items:
        place = venue(scene, item.place_evidence_id, item.start)
        assert place_opening_state(place, item.start, item.end) == "open"


def test_frozen_candidate_reproduces_whole_validation_and_respects_order() -> None:
    import json
    from dataclasses import asdict
    from pathlib import Path

    from eval.evolve.walk_report import compare, decision, digest
    from eval.evolve.walk_validation import validation

    review = (
        Path(__file__).resolve().parents[3] / "docs/phase2/evolution/walk-choice/candidate.json"
    )
    archive = json.loads(review.read_text(encoding="utf-8"))
    rule = fit_choice()
    assert asdict(rule) == archive["candidate"]
    assert digest(asdict(rule)) == archive["candidate_sha256"]
    groups = validation()
    results = {
        group: {"3": compare(cases, rule, 3, interchangeable=True)}
        for group, cases in groups.items()
    }
    assert decision(results) == archive["decision"] == "manual_review"
    for metric, expected in (("wins", 18), ("losses", 0), ("more_queries", 0), ("queries", 2730)):
        assert sum(b["3"]["candidate"][metric] for b in results.values()) == expected
    assert sum(b["3"]["inbound"]["edited"] for b in results.values()) == 723
    assert all(b["3"]["candidate"]["wins"] > 0 for b in results.values())
    # 输入同样位置，用户没有允许调整顺序时，保留固定顺序。
    for cases in groups.values():
        for case in cases:
            assert not rule.swap(case.scene.gaps, case.points, transport="walk")
