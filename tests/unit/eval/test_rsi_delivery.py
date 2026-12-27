"""P-359 只允许显式的整段比较。未授权、陈旧或没有真实交付的动作不计。"""

from datetime import date
from pathlib import Path

import pytest

from backend.domain.travel_request import TravelRequest
from eval.v3.delivery_replay import compare_requested


def test_comparison_requires_current_complete_request_and_no_pending_action() -> None:
    req = TravelRequest(
        city="大阪",
        start_date=date(2026, 12, 11),
        end_date=date(2026, 12, 13),
        adults=2,
        child_ages=(),
        rooms=1,
    )
    message = "请帮我比较几家酒店。"
    assert compare_requested(message, req, {})
    assert compare_requested("帮我查几家酒店放在一起比较", req, {})
    for key in (
        "pending_draft",
        "awaiting_travel_details",
        "selected_hotel_stays",
        "bookings",
        "lodging_skipped",
    ):
        assert not compare_requested(message, req, {key: True})
    assert not compare_requested(message, req.model_copy(update={"end_date": None}), {})
    assert not compare_requested(message, req.model_copy(update={"end_date": req.start_date}), {})
    for text in (
        "先别查几家酒店放在一起比较。",
        "朋友说请帮我比较几家酒店。",
        "请帮我比较几家酒店。等我确认再查。",
        "不用了，撤回查酒店的请求。",
        "请帮我比较几家酒店，只查一晚。",
        "比较几家酒店，直接订好。",
        "如果改到东京，请帮我比较几家酒店。",
        "只比较这两家酒店",
        "不要比较酒店",
    ):
        assert not compare_requested(text, req, {})


def test_live_configuration_cannot_accept_an_offline_actor(tmp_path: Path) -> None:
    from eval.v3.run import OfflineRuntime, TrialConfig

    with pytest.raises(ValueError, match="离线"):
        TrialConfig(True, False, tmp_path, {}, offline_factory=OfflineRuntime)


def test_joint_minimum_requires_new_first_hits_as_well_as_stability() -> None:
    from scripts.devtools.rsi_benchmark import joint_minimum

    assert joint_minimum([13, 7, 6, 16]) == 21
    assert joint_minimum([0, 0, 10, 20]) is None
    assert joint_minimum([3, 0, 8, 19]) == 7
    assert joint_minimum([10, 0, 0, 20]) == 7
    assert joint_minimum([3, 0, 0, 27]) == 7
    with pytest.raises(ValueError):
        joint_minimum([1, 1, 1, -1])


def test_injected_delivery_is_rejected_if_replay_or_click_proof_is_missing() -> None:
    from dataclasses import replace

    from eval.v3.delivery_replay import Result, changes

    missed = Result(False, ("shown",), (), ("a",), 1, 0, 0, 0, 1)
    repaired = Result(True, (), (), ("a",), 1, 1, 1, 1, 2)
    assert changes(missed, repaired) == (True, False)
    assert changes(missed, replace(repaired, success=False, failed=("another",))) == (False, True)
    for invalid in (
        replace(missed, failed=("another",)),
        replace(repaired, panels=2),
        replace(repaired, repaired=0),
    ):
        with pytest.raises(ValueError, match="额外动作"):
            changes(missed, invalid)
    with pytest.raises(ValueError, match="额外动作"):
        changes(replace(missed, available=0), replace(repaired, available=0))
    with pytest.raises(ValueError, match="报价"):
        changes(missed, replace(repaired, searches=("b",)))
    with pytest.raises(ValueError, match="回执"):
        changes(missed, replace(repaired, selected=0))
    with pytest.raises(ValueError, match="对照"):
        changes(repaired, replace(repaired, success=False))


def test_event_binding_requires_matching_run_owner_and_tool_pairs(tmp_path: Path) -> None:
    from uuid import uuid4

    from backend.domain.execution import RunContext, RuntimeEvent
    from backend.providers.claude_agent.events import EVENT
    from eval.evolve.receipt_replay import event_index

    ctx = RunContext(uuid4())
    call = uuid4()
    root = tmp_path / str(ctx.user_id) / str(ctx.session_id)
    root.mkdir(parents=True)
    path = root / f"events-{ctx.run_id}.jsonl"
    owner = {str(ctx.run_id): ("trace", 1)}
    start = RuntimeEvent(ctx, "tool_started", tool_name="stage_plan_change", tool_call_id=call)
    end = RuntimeEvent(ctx, "tool_finished", tool_name="stage_plan_change", tool_call_id=call)
    with pytest.raises(ValueError, match="缺"):
        event_index(tmp_path, owner)
    first, last = RuntimeEvent(ctx, "started"), RuntimeEvent(ctx, "completed")
    for invalid in (
        (first, start, end),
        (first, last, last),
        (first, start, last),
        (first, end, start, last),
        (first, start, end, end, last),
        (start,),
        (end, start),
        (start, end, end),
        (RuntimeEvent(RunContext(uuid4()), "started"),),
    ):
        path.write_bytes(b"\n".join(EVENT.dump_json(e) for e in invalid))
        with pytest.raises(ValueError, match="回执"):
            event_index(tmp_path, owner)
    valid = (first, start, end, last)
    path.write_bytes(b"\n".join(EVENT.dump_json(e) for e in valid))
    assert event_index(tmp_path, owner) == {("trace", 1): valid}


def test_triplet_targets_use_the_same_baseline_and_keep_above_range_results() -> None:
    from scripts.devtools.rsi_benchmark import targets

    before = {str(i): 3 if i < 17 else 0 for i in range(30)}
    after = {str(i): 3 if i < 20 else 0 for i in range(30)}
    assert targets(before, after)["meets_counts"]
    assert targets(before, after | {"20": 3, "21": 3})["meets_counts"]
    assert not targets(before, after | {"19": 2})["meets_counts"]
    assert not targets(before | {"19": 1}, after)["meets_counts"]
    assert not targets(after, after | {"20": 3, "21": 3})["meets_counts"]
    with pytest.raises(ValueError):
        targets(before, after | {"extra": 0})


def test_retry_diagnostic_stops_at_a_new_tool_or_a_successful_retry() -> None:
    from scripts.devtools.rsi_coverage import retry_evidence

    # 同轮查了新证据、已拿到结果或遇到另一个用户请求后，不能累计前面的失败。
    assert retry_evidence(["validation", "conflict", "ok", "blocked"]) == {1: "conflict", 2: "ok"}
    assert retry_evidence(["validation", "other", "blocked"]) == {}
    assert retry_evidence(["validation", "blocked", "validation", "ok"]) == {1: "blocked"}
    assert retry_evidence(["conflict"]) == {}
