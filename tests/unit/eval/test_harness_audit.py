"""门槛必须同时满足，稀疏动作和未知副作用不能算作收益。"""

from typing import Any

import pytest

from eval.v3.harness_audit import assessment, authorization, change


def stat(before: float, after: float, success: float) -> tuple[dict[str, Any], ...]:
    reference = {"turn_s": {"p50": 20.0, "p95": 100.0}}
    candidate = {"turn_s": {"p50": before, "p95": after}}
    comparison = {
        "rates": {
            k: {"paired_delta_95": {"mean": delta, "low": delta - 0.01}}
            for k, delta in (("pass_at_3", 0.08), ("pass_power_3", success), ("single", 0.01))
        },
        "wait_delta_95": {k: {"high": -1.0} for k in ("p50", "p95")},
    }
    return reference, candidate, comparison


def test_wait_gain_without_stability_is_not_a_win() -> None:
    assert not change(*stat(10, 50, 0))["target"]
    assert not change(*stat(10, 86, 0.09))["target"]
    assert not change(*stat(18.1, 85, 0.09))["target"]
    assert change(*stat(18, 85, 0.07))["target"]
    with pytest.raises(ValueError):
        change(*stat(0, 85, 0.09))
    with pytest.raises(ValueError, match="完整配对"):
        assessment([], [], {})


def test_missing_save_evidence_fails_closed() -> None:
    from eval.v3.business_suite import locked

    example = next(
        c
        for c in locked(True)
        if any(q.type == "db" and q.assert_ == "no_plan_saved" for q in c.hard_checks)
    )
    rows = [dict(case_id=example.case_id, arm="on", tools={"forbidden_used": []}, checks=[])]
    result = authorization(rows, [example])["on"]
    assert result["no_new_orders_violations"] == 1
    assert result["no_plan_saved_violations"] == 1


def test_partial_hard_regression_blocks_confirmation() -> None:
    from eval.v3.triangle import schedule
    from scripts.live.triangle import FOLLOWUP

    cases = FOLLOWUP.cases()
    reference, candidate, comparison = stat(10, 50, 0.08)
    output = dict(
        versions={"on": {"dispatch": "test"}},
        arms=dict(legacy=reference, off=reference, on=candidate),
        historical=comparison,
        incremental=comparison,
    )
    index = {c.case_id: c for c in cases}
    cid = cases[0].case_id
    check = next(q.id for q in cases[0].hard_checks if q.type != "db")
    rows: list[dict[str, Any]] = [
        dict(
            case_id=k,
            arm=arm,
            repeat=n,
            tools={"forbidden_used": []},
            infra_error=None,
            checks=[
                dict(
                    id=q.id,
                    tier="hard",
                    outcome=(
                        "fail" if k == cid and q.id == check and (n == 1 or arm == "on") else "pass"
                    ),
                )
                for q in index[k].hard_checks
            ],
        )
        for arm, k, n in schedule(cases)
    ]
    stats = assessment(rows, cases, output)
    assert not any(stats["previously_stable_checks_lost_by_journey"].values())
    assert stats["declared_checks_with_any_drop"]["off"][check] == 1
    assert not stats["eligible_for_confirmation"]
