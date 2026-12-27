"""全过优先，守住已达到的两项比例。"""

import pytest

from eval.evolve.stability_target import assess, minimum_wins, requirements

ONE = (True, False, False)
TWO = (True, True, False)
THREE = (True,) * 3
NONE = (False,) * 3


def test_percentages_are_joint_integer_constraints() -> None:
    assert requirements(12) == (26, 10, 8)
    assert requirements(30) == (65, 25, 20)
    with pytest.raises(ValueError):
        requirements(0)
    assert minimum_wins([3] * 5 + [2, 2] + [1] * 3 + [0, 0]) == 4
    # 多出的二胜分散在不同旅程，不能以总胜场代替稳定。
    assert minimum_wins([3] * 7 + [2] * 5) == 1
    assert minimum_wins([3] * 8 + [0] * 4) == 2
    assert minimum_wins([3] * 8 + [1, 1, 0, 0]) == 0


def test_current_coverage_can_be_preserved() -> None:
    before = {str(i): s for i, s in enumerate([THREE] * 5 + [TWO] * 2 + [ONE] * 3 + [NONE] * 2)}
    after = dict(before)
    for i in (5, 6, 7):
        after[str(i)] = THREE
    assert assess(before, after)["meets_rates"] is True
    assert assess(before, after)["blocks"] == []
    assert assess(before, before)["meets_rates"] is False
    after["9"] = NONE
    report = assess(before, after)
    assert report["meets_rates"] is False and "coverage_floor" in report["blocks"]
    with pytest.raises(ValueError):
        assess(before, {"wrong": ONE})
    with pytest.raises(ValueError):
        assess(before, dict(before, invalid=(True,)))
    with pytest.raises(ValueError):
        assess({"k": (1, 1, 0)}, {"k": THREE})  # type: ignore[dict-item]


def test_archive_has_only_two_versions_and_no_new_experiment() -> None:
    from scripts.devtools.rsi_outcomes import stability_report

    report = stability_report()
    assert report["decision"] == "offline_only"
    assert report["blocks"] and "missing_pairs" in report["blocks"]
    assert report["historical"]["after"]["by_wins"] == [2, 3, 2, 5]
    assert report["historical"]["before"]["success"] == 19
    assert report["historical"]["after"]["success"] == 22
    assert report["historical"]["minimum_extra_successes"] == 4
    assert report["historical"]["meets_rates"] is False
    assert report["new_version"] is None
    assert "off" not in report["historical"]
