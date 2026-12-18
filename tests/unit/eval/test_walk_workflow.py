from datetime import UTC, datetime
from uuid import UUID

import pytest

from backend.domain.draft_edits import edit_goal
from eval.evolve.edit_world import Scenario, original, venue
from eval.evolve.walk_workflow import FailedEdit, learn, prepare
from tests.unit.domain.test_itinerary import request

SCENE = Scenario(0, "京都", (25, 25), ())
TEXT = "只把第一天上午的景点换成室内博物馆，甲乙都可以。其他都别动。"
LOCK = FailedEdit(False, ("patch_item_locked",))
GAP = FailedEdit(False, ("draft_edit_conflict:route_gap", "draft_edit_goal:time"))
ROUTE = FailedEdit(False, ("draft_edit_conflict:route_scope",))
FACTS = {UUID(int=i): venue(SCENE, UUID(int=i), datetime.now(UTC)) for i in range(1, 6)}


def test_no_raw_content_or_duplicate_votes() -> None:
    assert not learn([FailedEdit(True, LOCK.tags), FailedEdit(False, ("free text",))])
    assert learn([GAP, GAP]) == learn([GAP])
    assert learn([ROUTE]) != learn([GAP])


def test_bind_only_current_references_and_ignore_other_targets() -> None:
    content = original(SCENE)
    target = content.items[1]
    goal = edit_goal(TEXT)
    rules = learn([LOCK, GAP, ROUTE])
    assert not prepare(rules, None, content, request(), FACTS)
    assert not prepare(frozenset(), goal, content, request(), FACTS)
    assert not prepare(rules, goal, content, request(), {})
    info = prepare(rules, goal, content, request(), FACTS)
    assert info["target_item_id"] == str(target.item_id)
    assert info["minutes"] == [25, 25]
    assert str(content.items[0].item_id) not in str(info)
    assert not prepare(
        rules, goal, original(Scenario(0, "京都", (25, 25), (), "locked")), request(), FACTS
    )


def test_ambiguous_target_never_yields_an_action() -> None:
    ambiguous = {**FACTS, UUID(int=1): FACTS[UUID(int=4)]}
    content = original(SCENE)
    goal = edit_goal(TEXT)
    rules = learn([LOCK, GAP, ROUTE])
    assert not prepare(rules, goal, content, request(), ambiguous)
    rules = learn([LOCK, GAP, ROUTE, FailedEdit(False, ("draft_edit_goal:ambiguous",))])
    assert set(prepare(rules, goal, content, request(), ambiguous)) == {"clarify"}


def test_diagnose_field_drift_and_invalidated_draft() -> None:
    from eval.evolve.walk_workflow import diagnose

    fields = frozenset({"note", "place_evidence_id", "route_evidence_id"})
    notes = diagnose(completed=False, changed_fields=fields, stale_after_update=1)
    assert learn([notes]) == {"note"}
    assert not learn([diagnose(completed=True, changed_fields=fields, stale_after_update=4)])
    stale = diagnose(completed=False, changed_fields=frozenset(), stale_after_update=2)
    assert learn([stale]) == {"revision"}
    hints = prepare(learn([notes, stale]), edit_goal(TEXT), original(SCENE), request(), FACTS)
    assert "revision" in hints and "note" in hints
    assert "target_item_id" not in hints


def test_preview_never_starts_paid_trials(capsys: pytest.CaptureFixture[str]) -> None:
    from scripts.live.walk_replay import main, sections

    assert main(["--batch", "fresh"]) == 0
    assert "预览" in capsys.readouterr().out
    assert not sections("A") and not sections("B")
    assert sections("C") == sections("D")
    assert sections("E") - sections("C") == {"note", "revision"}


def test_only_matching_itinerary_display_counts() -> None:
    from dataclasses import replace
    from uuid import uuid4

    from backend.domain.execution import RunContext, RuntimeEvent
    from scripts.live.walk_replay import displayed

    draft, plan = uuid4(), uuid4()
    event = RuntimeEvent(
        RunContext(uuid4(), uuid4()),
        "presentation",
        tool_name="present_travel_result",
        presentation={"data": {"draft_id": str(draft), "plan_id": str(plan)}},
    )
    assert displayed([event], draft, plan)
    data = {"component": "itinerary", "draft_id": str(draft), "plan_id": str(plan)}
    full = replace(event, presentation={"status": "ok", "data": data})
    assert displayed([full], draft, plan)
    assert not displayed(
        [replace(full, presentation={"status": "error", "data": data})], draft, plan
    )
    wrong = {**data, "component": "choice"}
    assert not displayed([replace(full, presentation={"status": "ok", "data": wrong})], draft, plan)
    assert not displayed([replace(event, code="conflict")], draft, plan)
    assert not displayed([event], draft, uuid4())
    assert not displayed([replace(event, tool_name="estimate_routes")], draft, plan)
    assert not displayed(
        [replace(event, presentation={"data": {"draft_id": str(plan), "plan_id": str(draft)}})],
        draft,
        plan,
    )


def test_claim_of_two_feasible_venues_needs_both_route_pairs() -> None:
    from scripts.live.walk_replay import audit_both_venues

    answer = "桥西馆和松林馆两家都能去，所以先选桥西馆。"
    assert audit_both_venues(answer, 2)
    assert not audit_both_venues(answer, 4)
    assert not audit_both_venues("只核实了其中一家。", 2)
    assert not audit_both_venues("不能说两家都能去。", 2)
    assert not audit_both_venues("两家都能去吗？还不知道。", 2)


def test_must_request_live_explicitly() -> None:
    from scripts.live.walk_replay import main

    with pytest.raises(SystemExit) as exc:
        main(["--batch", "pilot", "--li"])
    assert exc.value.code == 2
