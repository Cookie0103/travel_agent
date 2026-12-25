"""端到端评测的用户、事实、分母。"""

from pathlib import Path

import pytest

from eval.v3.cases import StateCheck
from eval.v3.report import write_reports
from eval.v3.score import Observation, run_check
from eval.v3.user import effective_answers


def test_typed_children_override_default_only_in_present_text_group() -> None:
    groups = [
        {"key": "children", "allow_text": True, "selected": ["none"]},
        {"key": "pace", "selected": ["standard"]},
    ]
    card: dict[str, object] = {"form": {"groups": groups}}
    assert effective_answers(
        card, {"children_text": ("6岁",), "absent_text": ("x",), "pace_text": ("x",)}
    ) == {"children_text": ("6岁",), "pace": ("standard",)}


def test_segment_alias_does_not_hide_wrong_city_date_or_order() -> None:
    expected = [{"city": "东京", "arrive": "2026-11-01"}, {"city": "福冈"}]
    check = StateCheck.model_validate(
        dict(id="route", type="state", expect={"request": {"segments": expected}})
    )
    actual = [dict(expected[0], city="東京市"), {"city": "福岡"}]

    def grade(segments: object) -> str:
        return run_check(check, Observation(state={"request": {"segments": segments}}))[0]

    assert grade(actual) == "pass"
    assert grade(actual[::-1]) == "fail"
    assert grade([dict(actual[0], arrive="2026-11-02"), actual[1]]) == "fail"
    assert grade([actual[0], {"city": "札幌"}]) == "fail"


@pytest.mark.parametrize("ids", [["a", "b"], ["a"]])
def test_missing_entire_task_cannot_inflate_pass_metrics(tmp_path: Path, ids: list[str]) -> None:
    rows: list[dict[str, object]] = [
        dict(
            case_id="a",
            category="main_flow",
            trial=t,
            repeat=t,
            status="passed" if t == 2 else "failed",
            success=t == 2,
            reason="test",
            total_s=1,
            ttfua_s=1,
            max_turn_s=1,
        )
        for t in range(1, 4)
    ]
    summary = write_reports(tmp_path, {"cases": ids, "run_name": "example"}, rows, 3, None)
    assert summary["pass_at_3"] == (1 if len(ids) == 1 else None)
    assert summary["pass_power_3"] == (0 if len(ids) == 1 else None)


def test_cold_start_hotel_supply_uses_target_segments_only() -> None:
    from eval.v3.cases import V3Case
    from eval.v3.feasibility import scopes

    segments = [
        {"city": "京都", "arrive": "2026-11-01", "depart": "2026-11-06"},
        {"city": "東京", "arrive": "2026-11-06", "depart": "2026-11-14"},
    ]
    check = {"type": "state", "id": "stays", "expect": {"request": {"segments": segments}}}
    case = V3Case.model_validate(
        dict(
            case_id="cold",
            title="京都到东京",
            category="main_flow",
            user_script=[{"say": "京都东京两周"}],
            rubric=[{"id": f"r{i}", "q": "满意吗"} for i in range(3)],
            hard_checks=[check],
        )
    )
    initial, final = scopes(case)
    assert initial.segments is None
    assert final and final.segments and final.segments[-1].city == "東京"
    assert str(final.start_date) == "2026-11-01" and str(final.end_date) == "2026-11-14"


def test_missing_first_repeat_is_not_silently_excluded() -> None:
    from eval.v3.report import pass_power

    rows: list[dict[str, object]] = [
        dict(case_id=c, repeat=t, status="passed") for c, t in (("a", 1), ("b", 2))
    ]
    assert pass_power(rows, 1, 3)["pass_power_k"] is None


def test_locked_input_groups_are_distinct_and_match_audit() -> None:
    import json

    from eval.v3.business_suite import LOCK, audit, locked

    assert audit() == json.loads(LOCK.read_bytes())
    assert len(locked(False)) == 305 and len(locked(True)) == 6


def test_quote_respects_trip_total_not_per_night() -> None:
    from eval.v3.cases import V3Case
    from eval.v3.feasibility import scopes

    case = V3Case.model_validate(
        dict(
            case_id="price",
            title="总预算",
            category="commerce",
            user_script=[{"say": "总共两万"}],
            rubric=[{"id": f"r{i}", "q": "核对金额"} for i in range(3)],
            hard_checks=[
                {
                    "type": "request_field",
                    "field": "lodging_budget_upper",
                    "op": "equals",
                    "value": 20000,
                    "id": "limit",
                },
                {
                    "type": "state",
                    "id": "unit",
                    "expect": {
                        "request": {"lodging_budget": {"basis": "total", "currency": "JPY"}}
                    },
                },
            ],
        )
    )
    _, final = scopes(case)
    assert final and final.lodging_budget and final.lodging_budget.basis == "total"


def test_stratified_slice_is_fixed_and_only_uses_locked_tasks() -> None:
    from eval.v3.business_suite import COUNTS, locked

    sample = locked(False, sample=True)
    assert len(sample) == 10 and [c.case_id.split("-")[1] for c in sample] == list(COUNTS)
    assert all(c in locked(False) for c in sample)
    with pytest.raises(ValueError):
        locked(True, sample=True)
