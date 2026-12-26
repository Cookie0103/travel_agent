"""匿名决策反例可淘汰流程，不能把上次的成功动作视为命中业务授权。"""

from pathlib import Path

import pytest

from backend.tools.hotel_followup import Program
from eval.evolve import hotel_followup
from eval.evolve.hotel_followup import Decision, learn, score


def test_only_non_regressing_actions_survive() -> None:
    first = Decision(True, "show", 1300)
    later = Decision(False, "show", 1800)
    assert learn([]) == Program("manual")
    assert learn([first]) == Program("first")
    assert learn([first, later]) == Program("full")
    extra = [first, later, Decision(False, "other")]
    assert learn(extra) == Program("first")
    assert learn(extra + [Decision(True, "empty_panel")]) == Program("manual")
    assert score(extra, Program("first")).historical_gap_ms_p50 == 1300


def test_frozen_policy_and_synthetic_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = learn()
    assert selected == Program("first")
    results = hotel_followup.challenge(selected)
    assert results["protected"] >= 10 and not results["false_triggers"]
    assert results["eligible_triggered"] and not results["after_other_tool"]
    assert hotel_followup.challenge(Program("full"))["after_other_tool"]
    fake = tmp_path / "fake.json"
    fake.write_bytes(hotel_followup.frozen() + b" ")
    monkeypatch.setattr(hotel_followup, "ARCHIVE", fake)
    with pytest.raises(ValueError, match="聚合"):
        learn()


def test_both_journeys_must_support_each_position() -> None:
    from eval.evolve.hotel_followup import POLICIES, replicated

    def report(*rows: Decision) -> dict[Program, hotel_followup.Score]:
        return {p: score(list(rows), p) for p in POLICIES}

    a = Decision(True, "show", 1500)
    b = Decision(False, "show", 1200)
    assert replicated([report(a, a, b, b)]) == Program("manual")
    assert replicated([report(a, a), report(a, b)]) == Program("first")
    assert replicated([report(a, b), report(a, b)]) == Program("full")
    assert replicated([report(a, b), report(a, b, Decision(True, "other"))]) == Program("manual")
