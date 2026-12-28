from dataclasses import replace

import pytest

from backend.domain.travel_request import TravelRequest
from eval.evolve.visit_replay import INITIAL, OMITTED
from eval.evolve.visit_revision import expanded, propose, trial
from eval.evolve.visit_search import fit
from scripts.devtools.rsi_comparison import comparison


def test_idle_turn_does_not_invent_a_new_party_or_lose_a_room() -> None:
    current = INITIAL.model_copy(update={"adults": 2})
    text = "不想太赶，清水寺必去。"
    program = fit().candidate
    assert propose(OMITTED, text, current, program, frozenset()) == OMITTED
    fixed = propose(OMITTED, text, current, program, frozenset({"isolate"}))
    assert fixed.expected_revision == 0 and fixed.set_fields.adults == 2
    assert fixed.set_fields.hard_constraints == ("房型：禁烟", "必去：清水寺")
    assert not fixed.remove_hard_constraints and not fixed.clear
    for changed in (
        current.model_copy(update={"revision": 1}),
        TravelRequest(adults=2, hard_constraints=("第二天留空",)),
        TravelRequest(adults=2, soft_constraints=("先别安排行程",)),
    ):
        assert propose(OMITTED, text, changed, program, frozenset({"isolate"})) == OMITTED


@pytest.mark.parametrize(
    "text",
    [
        "清水寺必去，等我确认后再登记。",
        "如果天气好，清水寺必去。",
        "朋友说，清水寺必去。",
        "清水寺必去，先别记录。",
        "不想太赶，清水寺必去？",
        "清水寺必去，禁止新增。",
        "撤回清水寺必去。",
    ],
)
def test_original_authority_is_not_extended(text: str) -> None:
    current = TravelRequest(adults=2)
    assert (
        propose(OMITTED, text, current, fit().candidate, frozenset({"register", "isolate"}))
        == OMITTED
    )


def test_conditional_search_is_driven_only_by_reflection_errors() -> None:
    parent = fit()
    rows = expanded(parent.train)
    assert (
        trial(parent.candidate, tuple(p for p in rows if p.kind == "background"))[0] == frozenset()
    )
    selected, history = trial(parent.candidate, rows)
    assert selected and history
    assert all(not h["lost"] for h in history if h["kept"])
    example = next(p for p in rows if p.kind == "pace" and p.current.adults == 2)
    counter = replace(example, expected=INITIAL.hard_constraints, targets=())
    assert not trial(parent.candidate, (example, counter))[0]


def test_primary_plan_never_calls_historical_rule_screens(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("新流程不得增加手写规则对照")

    monkeypatch.setattr("eval.evolve.visit_search.experiment", forbidden)
    monkeypatch.setattr("scripts.devtools.rsi_legacy_preflight.screen", forbidden)
    monkeypatch.setattr("eval.evolve.draft_completion.report", forbidden)
    result = comparison(verify_local=False)
    assert result["arms"] == ["original", "frozen_rsi"]
    history = result["historical"]
    assert history["batch"] == "P-338" and history["journeys"] == 12
    assert history["original"]["by_wins"] == [5, 1, 0, 6]
    assert history["original"]["success"] == 19 and history["original"]["hits"] == 7
    assert history["original"]["stable"] == 6 and history["frozen_rsi"]["stable"] == 3
    assert result["target_percent"] == {
        "pass_power_3": 65,
        "pass_at_1": [65, 69],
        "pass_at_3": [65, 69],
    }
    assert result["required_net"] == {"pass_power_3": 1, "pass_at_1": 7, "pass_at_3": 3}
    retired = result["retired"]
    assert retired["by_wins"] == [13, 7, 6, 16] and retired["minimum_session_repairs"] == 18
    assert len(retired["missing"]) == 42
    assert sum(len(row) for row in retired["missing"].values()) == 59
    assert retired["missing"]["biz-plan-019"] == [2, 3]
    assert retired["missing"]["biz-plan-001"] == [1, 2, 3]
    assert result["primary"] == "pass_power_3"
    assert result["planned_sessions"] == 180 and result["needed_for_30"] == 20
    assert result["new_real_journeys"] == 0 and result["decision"] == "offline_only"
    assert result["blocks"] and all("fixed" not in b for b in result["blocks"])
    assert result["learning"]["validation"]["sources"] == 26
    assert result["learning"]["validation"]["lost"] == []


@pytest.mark.parametrize(
    "text",
    [
        "尚未确认二条城必去。",
        "移除二条城必去。",
        "绝非二条城必去。",
        "等确认后二条城必去。",
        "从未存在的山必去。",
        "大阪城必去。",
        "12月16日到18日带7岁的孩子去京都，二条城必去。",
    ],
)
def test_registered_place_must_resolve_in_this_trip(text: str) -> None:
    from datetime import date

    current = TravelRequest(
        city="京都",
        adults=2,
        start_date=date(2026, 11, 3),
        end_date=date(2026, 11, 4),
        child_ages=(),
    )
    assert (
        propose(OMITTED, text, current, fit().candidate, frozenset({"register", "isolate"}))
        == OMITTED
    )


def test_number_in_place_or_child_cannot_replace_an_adult_count() -> None:
    from scripts.devtools.rsi_comparison import _party

    assert _party("三个成人和一个7岁孩子，两间房，上野动物园必去。") == 3
    assert _party("三名成人，二条城必去。") == 3
    assert _party("两个大人带一个11岁孩子") == 2
    assert _party("两个成人，也许三个成人") is None
    assert _party("只有二条城必去。") is None


def test_previous_failures_form_one_regression_source_not_extra_validation_data() -> None:
    from eval.evolve.visit_revision import experiment

    _, _, record = experiment()
    from typing import Any

    r: dict[str, Any] = record
    assert r["memory"]["sources"] == 1 and r["memory"]["samples"] == 3
    assert r["memory"]["after"] == [True, True, True]
    assert r["reflection"]["sources"] == 25 and r["validation"]["sources"] == 26
    assert r["memory"]["before"] == [False, False, True]
    assert set(r["memory"]["source_by_index"]).isdisjoint(
        r["reflection"]["source_by_index"] + r["validation"]["source_by_index"]
    )
