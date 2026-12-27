"""冻结同一原系统、三次判分和不同失败覆盖范围。"""

import pytest

from scripts.devtools.rsi_benchmark import benchmark, delta, potential
from scripts.devtools.rsi_pairs import audit


def test_p355_primary_requires_net_hits_and_successes_but_keeps_stability_separate() -> None:
    a = {str(i): 0 for i in range(30)}
    b = a | {"0": 3, "1": 3, "2": 1}
    assert delta(a, b)["p355_meets_primary_threshold"]
    assert not delta(a, b)["meets_both"]
    assert not delta(a, b | {"1": 2})["p355_meets_primary_threshold"]
    assert not delta(a | {"4": 1}, b | {"2": 2})["p355_meets_primary_threshold"]
    assert not delta({"a": 0, "b": 0}, {"a": 3, "b": 3})["p355_meets_primary_threshold"]


def test_whole_failure_and_repeat_semantics() -> None:
    failed = {
        ("a", 1): {"visit", "other"},
        ("a", 2): {"visit"},
        ("a", 3): {"visit"},
        ("b", 1): set(),
        ("b", 2): {"activity_20261206"},
        ("b", 3): {"validator_opening_hours_10"},
    }
    result = potential(failed, {"visit", "activity", "opening_hours"})
    assert result["sessions"] == 4
    assert result["new_hits"] == ["a"]
    assert result["new_stable"] == ["b"]
    failed.pop(("a", 3))
    with pytest.raises(ValueError):
        potential(failed, {"visit"})


def test_reference_and_scope_do_not_drift() -> None:
    reports = audit()
    result = benchmark(reports, verify_local=False)
    anchor = result["P-339"]
    assert (anchor["legacy"]["success"], anchor["legacy"]["hits"], anchor["legacy"]["stable"]) == (
        31,
        13,
        7,
    )
    assert anchor["on_minus_legacy"]["pass_at_1_pp"] == 0
    assert anchor["on_minus_legacy"]["pass_at_3_pp"] == pytest.approx(100 / 18)
    assert anchor["on_minus_legacy"]["pass_power_3_pp"] == pytest.approx(-100 / 18)
    assert result["p355_required_for_30"] == (7, 3)
    assert result["stable_required_for_30"] == 20
    assert result["retired"]["required"] == (9, 3)
    assert result["retired"]["other"] == 23
    scope = result["retired"]["candidate"]
    assert scope["attempts"] == scope["absent_visit"] and len(scope["attempts"]) == 6
    assert result["retired"]["schedule"]["with_stage_call"] == 20
    assert result["budget"]["sessions"] == 378
    assert result["budget"]["projected_four_arms_cny"] == "39.50"
    for name, expected in {"fields": (5, 1, 2), "dates": (6, 2, 2), "schedule": (20, 6, 7)}.items():
        cap = result["retired"][name]
        assert (cap["sessions"], len(cap["new_hits"]), len(cap["new_stable"])) == expected
    arms = reports["P-339"]["arms"]
    arms["legacy"] = arms["off"]
    with pytest.raises(ValueError, match="原系统"):
        benchmark(reports, verify_local=False)


def test_repair_evidence_rejects_denominator_and_outcome_changes() -> None:
    from copy import deepcopy

    from scripts.devtools.rsi_repair import check_split, inspect_repair

    result = inspect_repair(benchmark(audit(), verify_local=False), verify_local=False)
    assert result["decision"] == "stop"
    assert "insufficient_legacy_opportunities" in result["blocks"]
    assert "missing_pre_action_state" in result["blocks"]
    assert "local_receipts_not_verified" in result["blocks"]
    data = result["injected"]["reflection"]
    assert data["tasks"] == 61 and result["injected"]["validation"]["tasks"] == 60
    for key in ["target_ids", "source_by_task", "gained_sources", "ceiling", "passed", "outcomes"]:
        changed = deepcopy(data)
        learned = changed["arms"]["learned"]
        if key == "target_ids":
            changed[key].pop()
        elif key == "source_by_task":
            changed[key].popitem()
        elif key == "gained_sources":
            changed[key].append("invented")
        elif key == "ceiling":
            changed[key]["extra_sources"].append("invented")
        elif key == "passed":
            learned[key] += 1
        else:
            learned[key][data["target_ids"][0]] = 1
        with pytest.raises(ValueError):
            check_split("reflection", changed)
