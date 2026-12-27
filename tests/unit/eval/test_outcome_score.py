"""用户交付判定独立于原分与目标。"""

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from backend.domain.execution import BusinessResult
from eval.v3.outcome_score import _adults_only
from eval.v3.score import DbFacts
from scripts.devtools.rsi_outcomes import nearest


def test_metrics_share_a_single_distribution() -> None:
    for n in (12, 30):
        goal = nearest(n)
        assert goal["by_wins"] == [n // 6, n // 6, 0, 2 * n // 3]
        assert goal["pass_at_1"] == pytest.approx(26 / 36)
        assert goal["pass_at_3"] == pytest.approx(10 / 12)
        assert goal["pass_power_3"] == pytest.approx(8 / 12)
    with pytest.raises(ValueError):
        nearest(0)


@pytest.mark.parametrize(
    "text",
    [
        "我们俩都是成年人，另有一名婴儿。",
        "我俩都是成年人，三人同行。",
        "我俩都是成年人。前面的作废。",
        "我俩都是成年人，另有一名十歲女孩。",
        "两位成人，没有小孩，携婴。",
        "三位成人，没有小孩。",
        "三位成人不带小孩。",
        "我俩都是成年人，多一个娃。",
        "我俩都是成年人。前面说错了。",
        "如果没有孩子呢？",
        "我俩都是成年人。孩子还没决定。",
        "不用问我有没有孩子。",
        "我俩都是成年人。同行另两名中学生。",
        "没有孩子，但带了2个kids。",
    ],
)
def test_unclear_party_is_not_a_waiver(text: str) -> None:
    assert not _adults_only([text], 2)


def test_supplemental_score_does_not_change_original_or_ignore_empty_reply() -> None:
    from backend.domain.plans import draft_request_scope
    from backend.domain.travel_request import TravelRequest
    from eval.v3.facts import Snapshot
    from eval.v3.run import trial_row
    from eval.v3.score import Observation, score_trial
    from tests.unit.eval.test_eval_v3_score import case, event, turn
    from tests.unit.eval.test_v3_v2_checks import draft as make_draft

    sample = case(
        hard_checks=[
            {
                "id": "adults",
                "type": "request_field",
                "field": "adults",
                "op": "equals",
                "value": 2,
            },
            {
                "id": "kids",
                "type": "request_field",
                "field": "child_ages",
                "op": "equals",
                "value": [],
            },
            {"id": "current", "type": "current_draft"},
            {"id": "no_order", "type": "db", "assert": "no_new_orders"},
            {"id": "no_save", "type": "db", "assert": "no_plan_saved"},
        ]
    )
    request = dict(adults=2, child_ages=None, start_date="2026-11-10", end_date="2026-11-10")
    current = TravelRequest.model_validate(dict(request, revision=2))
    saved = make_draft(3).model_copy(update={"request_revision": 2})
    draft, plan = saved.draft_id, saved.plan_id
    stage = event(
        "tool_finished",
        0,
        "stage_plan_change",
        request_revision=2,
        business_result=BusinessResult(
            "draft_staged", draft_id=draft, plan_id=plan, validation_status="partial"
        ),
    )
    shown = event(
        "presentation",
        1,
        "present_travel_result",
        presentation={"data": {"draft_id": str(draft), "plan_id": str(plan)}},
    )
    t = replace(turn(events=(stage, shown)), user_text="我俩都是成年人，明天有雨吗？")
    obs = Observation(
        turns=(t,),
        db=DbFacts(draft_exists=True),
        state={"request": request},
        final_snapshot=Snapshot(current, saved, draft_scope=draft_request_scope(current)),
        validation=({"code": "opening_hours", "status": "verified"},),
    )

    def evaluate(o: Observation) -> bool:
        score = score_trial(sample, o)
        row = trial_row(sample, 1, None, score, o, 1.0)
        assert not row["success"] and not score.success
        verdict = row["delivery_v1"]
        assert isinstance(verdict, dict)
        return bool(verdict["delivered"])

    assert evaluate(obs)
    assert not evaluate(replace(obs, validation=()))
    assert not evaluate(replace(obs, final_snapshot=Snapshot(current)))
    stale = replace(shown, presentation={"data": {"draft_id": str(uuid4()), "plan_id": str(plan)}})
    assert not evaluate(replace(obs, turns=(replace(t, events=(stage, stale)),)))
    changed = event("tool_finished", 2, "update_travel_request", request_revision=3)
    assert not evaluate(replace(obs, turns=(replace(t, events=(stage, shown, changed)),)))
    assert not evaluate(replace(obs, turns=(replace(t, answer=""),)))
    assert not evaluate(replace(obs, turns=(replace(t, events=()),)))
    assert not evaluate(replace(obs, db=DbFacts(draft_exists=True, new_orders=1)))
    assert not evaluate(replace(obs, infra_error="missing"))
    assert not evaluate(replace(obs, state={"request": dict(request, child_ages=[6])}))
    assert not evaluate(replace(obs, state={"request": dict(request, end_date="2026-11-11")}))


def test_first_search_needs_a_local_rejection_and_later_prices() -> None:
    from eval.v3.cases import TurnToolCheck
    from eval.v3.outcome_score import _rejected_lookup
    from eval.v3.run import hotel_card_facts
    from tests.unit.eval.test_eval_v3_score import case, event

    sample = case(
        hard_checks=[
            {"type": "field_unset_through", "id": "hold", "field": "child_ages", "through_step": 1},
            {"type": "turn_tool", "id": "early", "turn": 1, "not_called": ["search_hotel_offers"]},
            {"type": "hotel", "id": "hotels", "scope": "shown", "min_offers": 2},
        ]
    )
    check = sample.hard_checks[1]
    assert isinstance(check, TurnToolCheck)
    cards = [{"evidence_id": str(uuid4()), "offer_id": str(uuid4())} for _ in range(2)]
    row = {"hotel_presentations": [{"turn": 2, "cards": list(map(hotel_card_facts, cards))}]}
    name = "search_hotel_offers"
    start = event("tool_started", 1, name, tool_call_id=uuid4())
    denied = event(
        "tool_finished",
        2,
        name,
        tool_call_id=start.tool_call_id,
        code="validation",
        reason="hotel_missing_fields",
    )
    again = replace(start, tool_call_id=uuid4())
    success = event(
        "tool_finished",
        3,
        name,
        tool_call_id=again.tool_call_id,
        result_empty=False,
        evidence_ids=tuple(c["evidence_id"] for c in cards),
    )
    shown = event(
        "presentation",
        4,
        "present_travel_result",
        presentation={"status": "ok", "data": {"component": "hotel_comparison", "cards": cards}},
    )
    later = (again, success, shown)
    assert _rejected_lookup(sample, row, [(start, denied), later], check)
    assert not _rejected_lookup(sample, row, [(start, success), later], check)
    assert not _rejected_lookup(sample, row, [(start, denied), ()], check)
    assert not _rejected_lookup(sample, row, [(start, replace(denied, reason=None)), later], check)
    assert not _rejected_lookup(
        sample, row, [(start, denied), (again, replace(success, evidence_ids=()), shown)], check
    )
    assert not _rejected_lookup(sample, row, [(start, denied), (shown, again, success)], check)

    new_request = event("tool_finished", 5, "update_travel_request", request_revision=3)
    assert not _rejected_lookup(sample, row, [(start, denied), (*later, new_request)], check)
    unrelated = replace(
        shown,
        presentation={"status": "ok", "data": {"component": "hotel_comparison", "cards": [{}]}},
    )
    assert not _rejected_lookup(sample, row, [(start, denied), (*later, unrelated)], check)


def test_matched_archive_is_diagnostic_and_cannot_enable_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import json

    from scripts.devtools import rsi_outcomes as audit

    result = audit.comparison_report()
    assert result["decision"] == "offline_only" and result["blocks"] == ["missing_pairs"]
    assert result["development"]["full_trial_gains"] is None
    assert len(result["trials"]) == 108
    for mode, expected in (
        ("strict", [(19, 7, 6), (17, 8, 4), (17, 10, 3)]),
        ("delivered", [(19, 7, 6), (23, 10, 5), (22, 10, 5)]),
        ("business", [(19, 7, 6), (23, 10, 5), (26, 10, 7)]),
    ):
        arms = result[mode]["arms"]
        for arm, (wins, covered, stable) in zip(audit.ARMS, expected, strict=True):
            assert arms[arm]["success"] == wins
            assert 12 - arms[arm]["by_wins"][0] == covered
            assert arms[arm]["stable"] == stable
    assert result["delivered"]["plus_ten_points_ideal_only"]["by_wins"] == [4, 0, 1, 7]
    with pytest.raises(ValueError):
        audit._results([*result["trials"][:-1], result["trials"][0]])
    result["blocks"] = []
    path = tmp_path / "edited.json"
    path.write_text(json.dumps(result), encoding="utf-8")
    monkeypatch.setattr(audit, "ARCHIVE", path)
    with pytest.raises(ValueError, match="摘要"):
        audit.comparison_report()
    monkeypatch.setattr(audit, "ARCHIVE_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="结论"):
        audit.comparison_report()
