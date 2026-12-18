"""用能解释和不能解释的两类反例分别验证自进化。"""

from eval.evolve.edit_world import Scenario
from eval.evolve.walk_policy import fit, pace_first
from eval.evolve.walk_world import WalkCase, development

CLOSE = (35.0, 135.01)
FAR = (35.03, 135.0)
MUSEUM = (35.0, 135.0)


def test_same_slack_opposite_decisions_from_observable_facts() -> None:
    policy = fit()
    assert policy.outbound_first((45, 15), (CLOSE, FAR, MUSEUM), transport="walk")
    assert not policy.outbound_first((45, 15), (FAR, CLOSE, MUSEUM), transport="walk")
    for mode in ("transit", "taxi", None):
        assert not policy.outbound_first((45, 15), (CLOSE, FAR, MUSEUM), transport=mode)
    assert not policy.outbound_first((45, 15), None, transport="walk")
    assert not policy.outbound_first((45, 15), (CLOSE, (91.0, 135.0), MUSEUM), transport="walk")
    assert not policy.outbound_first((45, 0), (CLOSE, FAR, MUSEUM), transport="walk")
    assert pace_first((45, 15), (CLOSE, FAR, MUSEUM))


def test_policy_can_abstain_without_actionable_failures() -> None:
    scene = Scenario(0, "京都", (45, 15), ((15, 10), (30, 10)))
    case = WalkCase(scene, (CLOSE, FAR, MUSEUM, CLOSE))
    assert not fit((case,)).outbound_first(scene.gaps, (CLOSE, FAR, MUSEUM), transport="walk")
    assert fit(tuple(reversed(development()))) == fit()


def test_safety_gate_detects_adverse_coordinates_and_automatic_fallback() -> None:
    from dataclasses import replace

    from eval.evolve.walk_policy import Rule
    from eval.evolve.walk_report import compare, decision

    sample = WalkCase(
        Scenario(1, "京都", (45, 15), ((20, 50), (20, 15))), (CLOSE, FAR, MUSEUM, CLOSE)
    )
    # 相同的位置可能来自错误坐标，必须记录既有成功的丢失。
    corrupt = replace(sample, scene=replace(sample.scene, legs=((50, 15), (20, 10))))
    good = compare((sample,), Rule(120), 3)
    bad = compare((corrupt,), Rule(120), 3)
    assert good["candidate"]["wins"] == 1
    assert bad["candidate"]["losses"] == 1
    assert decision({"development": {"3": good}, "drift": {"3": bad}}) == "keep_baseline"
    assert decision({"only": {"3": compare((sample,), Rule(), 3)}}) == "keep_baseline"
