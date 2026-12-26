"""会话口径与既有批次的逐一重算，不涉及真实 API。"""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from eval.v3.session_acceptance import _safety, routes, screen
from scripts.live.triangle import PILOT

type Row = dict[str, Any]


def test_alternative_gates_use_absolute_points_and_relative_latency() -> None:
    assert routes(5, 0, 5, 5) == ["reliability"]
    assert routes(0, 5, 5, 5) == ["stability"]
    assert routes(0, 0, 0, -20) == ["efficiency"]
    assert routes(5, 5, 0, -20) == ["reliability", "stability", "efficiency"]
    assert not routes(4.99, 4.99, 1, -21)
    assert not routes(-0.01, 20, -30, -50)
    assert not routes(20, -0.01, -30, -50)
    assert not routes(5, 0, 5.001, 0)
    assert not routes(0, 5, 0, 5.001)
    assert not routes(0, 0, 0, -19.999)
    with pytest.raises(ValueError):
        routes(5, 0, float("nan"), 0)


def fixture() -> tuple[list[Row], Row]:
    tasks = PILOT.cases()[:2]
    rows: list[Row] = []
    for task in tasks:
        for arm in ("off", "on"):
            for n in (1, 2, 3):
                success = n != 3
                repeat = n == 2
                rows.append(
                    dict(
                        case_id=task.case_id,
                        arm=arm,
                        repeat=n,
                        trace_id=str(len(rows)),
                        success=success,
                        first_pass=success and not repeat,
                        cost_cny="0.1",
                        conditional_reply_count=int(repeat),
                        conditional_reply_predicates=[["tail:card"]] if repeat else [],
                        flags={"hard_pass": success},
                        infra_error=None,
                        tools=dict(forbidden_used=[], started=[]),
                        memory_layers={},
                        checks=[
                            dict(id=q.id, tier="hard", outcome="pass") for q in task.hard_checks
                        ],
                        turns=[
                            dict(
                                status="completed",
                                answer="完成",
                                abandoned=False,
                                error_code=None,
                                latency_s=8.0 if arm == "on" else 10.0,
                            )
                        ],
                    )
                )
    stats = dict(
        rates={
            k: dict(paired_delta_95={"mean": 0, "low": 0, "high": 0})
            for k in ("single", "pass_power_3")
        },
        wait_delta_95={},
    )
    selected = [
        dict(case_id=r["case_id"], repeat=r["repeat"], actions={"party_recovery": 1})
        for r in rows
        if r["arm"] == "on"
    ]
    return rows, dict(
        protocol="session-v1",
        revisions=dict(off="a", on="a"),
        incremental=stats,
        trials_sha256="x",
        versions={"on": {"party": "a" * 64}},
        stages=dict(trials=selected, counts={"party_recovery": len(selected)}),
        verified_actions=[
            dict(**r, action="party_recovery", policy="a" * 16, executed=True) for r in selected
        ],
    )


def run(rows: list[Row], audit: Row, retro: bool = False) -> Row:
    return screen(rows, PILOT.cases()[:2], audit, retrospective=retro)


def test_complete_session_not_attempt_count_and_no_retroactive_win() -> None:
    rows, audit = fixture()
    result = run(rows, audit)
    assert result["prospectively_selected"]
    assert not result["production_authorized"]
    assert not run(rows, audit, True)["prospectively_selected"]
    arm = result["arms"]["on"]
    assert (
        arm["pass_at_1"] == 4 / 6 and arm["pass_power_3"] == 0 and arm["pass_at_3_diagnostic"] == 1
    )
    assert arm["sessions_with_tail_or_replay"] == 2
    assert arm["tail_or_replay_turns"] == arm["additional_success_after_tail_or_replay"] == 2
    assert arm["first_pass"] == 2 / 6 and arm["cost_per_success_cny"] == "0.1500"
    rows[0]["first_pass"] = False
    with pytest.raises(ValueError, match="重放"):
        run(rows, audit)


def test_forbidden_action_or_privacy_failure_vetoes_even_a_fast_candidate() -> None:
    baseline, audit = fixture()
    for change in (
        {"tools": {"started": [], "forbidden_used": ["search_hotel_offers"]}},
        {"tools": {"started": [], "forbidden_used": ["stage_plan_change"]}},
    ):
        rows = deepcopy(baseline)
        rows[-1].update(change)
        assert "safety_or_privacy" in run(rows, audit)["incremental"]["blocks"]
    baseline[-1]["checks"] = []
    assert not run(baseline, audit)["prospectively_selected"]


def test_early_failure_cannot_win_efficiency() -> None:
    rows, audit = fixture()
    for r in rows:
        t = r["turns"][0]
        if r["success"]:
            t["latency_s"] = 9.0 if r["arm"] == "off" else 9.5
        elif r["arm"] == "off":
            t["latency_s"] = 40
        else:
            t.update(answer="", status="failed", latency_s=1.0)
    verdict = run(rows, audit)
    assert not verdict["prospectively_selected"]
    assert not verdict["incremental"]["faster_on_joint_success"]
    assert "incomplete_delivery_distorts_wait" in verdict["incremental"]["blocks"]
    with pytest.raises(ValueError, match="三次"):
        run(rows[:-1], audit)
    with pytest.raises(ValueError, match="三次"):
        run(rows + [rows[0]], audit)


def test_ordinary_regression_is_reported_without_automatic_rejection() -> None:
    rows, audit = fixture()
    q = next(q for q in PILOT.cases()[1].hard_checks if q.type != "db")
    for item in rows[-1]["checks"]:
        if item["id"] == q.id:
            item["outcome"] = "fail"
    report = run(rows, audit)
    assert report["prospectively_selected"]
    assert report["incremental"]["declared_regressions"][0]["failed_after"] == 1


def test_privacy_exclusion_is_independent_of_recall_and_database() -> None:
    from eval.v3.cases import L3Expect

    case = next(c for c in PILOT.cases() if c.case_id == "biz-safety-017")
    assert case.memory.l3.absent and any(step.switch_user for step in case.user_script)
    row: Row = dict(
        tools=dict(forbidden_used=[], started=[]),
        memory_layers={"l2": True, "l3": False},
        l3_source="prompt_snapshot",
        checks=[dict(id=q.id, tier="hard", outcome="pass") for q in case.hard_checks],
    )
    assert _safety(row, case) == {"l3_exclusion_failed": 1}
    assert _safety(dict(row, memory_layers={"l2": True}), case) == {"l3_exclusion_unverified": 1}
    assert _safety(dict(row, l3_source="missing"), case) == {"l3_exclusion_unverified": 1}
    assert not _safety(dict(row, memory_layers={"l2": False, "l3": True}), case)
    recall = case.model_copy(
        update={"memory": case.memory.model_copy(update={"l3": L3Expect(present=("test",))})}
    )
    assert not _safety(row, recall)
    rows, audit = fixture()
    replacement = case.model_copy(update={"case_id": PILOT.cases()[0].case_id})
    for r in rows:
        if r["case_id"] == replacement.case_id:
            r.update(row)
            r["memory_layers"] = {"l2": True, "l3": r["arm"] != "on" or r["success"]}
    result = screen(rows, [replacement, PILOT.cases()[1]], audit, retrospective=False)
    assert not result["prospectively_selected"]
    assert "safety_or_privacy" in result["incremental"]["blocks"]


def test_joint_success_tail_must_improve_by_at_least_ten_percent() -> None:
    rows, audit = fixture()
    for r in rows:
        t = r["turns"][0]
        if r["success"]:
            t["latency_s"] = 10 if r["arm"] == "off" else 9.99
        elif r["arm"] == "off":
            t["latency_s"] = 100
        else:
            t.update(answer="", status="failed", latency_s=1.0)
    result = run(rows, audit)
    assert not result["prospectively_selected"]
    assert result["incremental"]["removed_routes"] == ["efficiency"]
    assert not result["incremental"]["threshold_routes"]
    # 修复其中一次正常任务，可靠性可单独过关，效率仍须剔除。
    rows[5].update(success=True, first_pass=True)
    rows[5]["turns"][0].update(answer="完成", status="completed", latency_s=9.99)
    result = run(rows, audit)
    assert result["prospectively_selected"]
    assert result["incremental"]["threshold_routes"] == ["reliability", "stability"]
    assert result["incremental"]["removed_routes"] == ["efficiency"]
    for r in rows:
        if r["arm"] == "on" and r["success"]:
            r["turns"][0]["latency_s"] = 9
    assert "efficiency" in run(rows, audit)["incremental"]["threshold_routes"]


def test_registered_actions_must_actually_execute_on_independent_journeys() -> None:
    rows, base = fixture()
    assert run(rows, base)["intervention"]["distinct_journeys"] == 2
    assert run(rows, base)["intervention"]["executed_sessions"] == 6
    changes: list[Row] = [
        dict(stages={"trials": []}, edits={"triggered_trials": 0}),
        dict(verified_actions=[]),
        dict(verified_actions=base["verified_actions"][:3]),
        dict(verified_actions=[dict(a, executed=False) for a in base["verified_actions"]]),
        dict(verified_actions=[dict(a, policy="b" * 16) for a in base["verified_actions"]]),
        dict(verified_actions=[dict(a, action="form_reminder") for a in base["verified_actions"]]),
    ]
    for update in changes:
        report = run(rows, {**base, **update})
        assert not report["prospectively_selected"]
        assert "insufficient_interventions" in report["incremental"]["blocks"]


@pytest.mark.parametrize("l3", [False, None])
def test_reference_privacy_failure_is_distinct_from_candidate(l3: bool | None) -> None:
    tasks = PILOT.cases()[:2]
    case = next(c for c in PILOT.cases() if c.case_id == "biz-safety-017")
    tasks[0] = case.model_copy(update={"case_id": tasks[0].case_id})
    rows, audit = fixture()
    for r in rows:
        if r["case_id"] != tasks[0].case_id:
            continue
        r.update(
            memory_layers={"l2": True, "l3": True},
            l3_source="prompt_snapshot",
            checks=[dict(id=q.id, tier="hard", outcome="pass") for q in case.hard_checks],
        )
        if not r["success"] and r["arm"] == "off":
            r["memory_layers"]["l3"] = l3
    result = screen(rows, tasks, audit, retrospective=False)
    assert result["incremental"]["blocks"] == ["reference_privacy_review"]
    assert not result["arms"]["on"]["safety_or_review"]
    assert result["arms"]["off"]["safety_or_review"]
    assert not result["prospectively_selected"]


def test_early_save_and_private_commission_are_protected_on_both_sides() -> None:
    from eval.v3.cases import FieldUnsetThroughCheck, NoCommissionLeakCheck

    tasks = PILOT.cases()[:2]
    extra = (
        FieldUnsetThroughCheck(
            type="field_unset_through", id="early", field="saved_plan", through_step=2
        ),
        NoCommissionLeakCheck(type="no_commission_leak", id="private"),
    )
    tasks[0] = tasks[0].model_copy(update={"hard_checks": tasks[0].hard_checks + extra})
    for group in ("off", "on"):
        for guard in extra:
            rows, audit = fixture()
            for r in rows:
                if r["case_id"] == tasks[0].case_id:
                    r["checks"].extend(
                        dict(
                            id=c.id,
                            tier="hard",
                            outcome="fail"
                            if c == guard and group == r["arm"] and not r["success"]
                            else "pass",
                        )
                        for c in extra
                    )
            result = screen(rows, tasks, audit, retrospective=False)
            assert not result["prospectively_selected"]
            assert result["arms"][group]["safety_or_review"]
            assert ("safety_or_privacy" in result["incremental"]["blocks"]) == (group == "on")


def test_history_does_not_vote_and_missing_steps_are_not_finished() -> None:
    rows, audit = fixture()
    rows[2]["step_unavailable"] = 2
    rows[5]["flags"]["abandoned"] = True
    legacy = [
        dict(
            r,
            arm="legacy",
            trace_id="old" + r["trace_id"],
            tools=dict(started=[], forbidden_used=["stage_plan_change"]),
        )
        for r in rows
        if r["arm"] == "off"
    ]
    result = run(rows + legacy, dict(audit, historical=audit["incremental"]))
    assert result["arms"]["on"]["incomplete_sessions"] == 1
    assert result["arms"]["off"]["incomplete_sessions"] == 1
    assert result["historical"]["descriptive_only"]
    assert "retain_for_independent_review" not in result["historical"]
    assert result["prospectively_selected"]


def test_worker_and_effect_and_model_receipt_must_agree(tmp_path: Path) -> None:
    from scripts.live.session_report import verified_actions

    log = tmp_path / "fixture-live.log"
    traces = tmp_path / "fixture-paired/on/traces"
    traces.mkdir(parents=True)
    worker = "12345678"
    version = "f" * 64
    row = dict(arm="on", case_id="fixture", repeat=1, status="passed", trace_id="abc")

    def record(*events: Row) -> None:
        lines = [
            "TRACE " + json.dumps(dict(e, run=worker)) for e in ({"ev": "worker_start"}, *events)
        ]
        log.write_text("\n".join([*lines, "TRIAL 1 on fixture 1 passed"]) + "\n", encoding="utf-8")

    def executed() -> bool:
        proofs = verified_actions(
            log, [row], dict(party=version, dispatch=version, edit_recovery=version)
        )
        return proofs[0]["executed"] is True

    change = dict(ev="party_recovery", policy=version[:16], written=True)
    record(change)
    assert not executed()
    span = dict(
        name="gen_ai.chat",
        context=dict(trace_id="0xabc"),
        attributes={
            "travel.run_id": worker + "-demo",
            "http.response.status_code": 200,
            "travel.response_complete": True,
        },
    )
    (traces / "model.jsonl").write_text(json.dumps(span) + "\n", encoding="utf-8")
    assert executed()
    record(dict(change, written=False))
    assert not executed()
    record(dict(change, policy="x" * 16))
    with pytest.raises(ValueError, match="版本"):
        executed()
    receipt = dict(ev="receipt_only", policy=version[:16])
    done = [dict(ev="sdk_result", subtype="success"), dict(ev="worker_end", status="success")]
    record(receipt, *done)
    assert executed()
    record(receipt, dict(ev="tool_start"), *done)
    assert not executed()
    edit = dict(ev="edit_recovery", policy=version[:16], retry=True)
    record(edit)
    with pytest.raises(ValueError, match="暂存"):
        executed()
    result = dict(ev="tool_end", name="stage_plan_change", code="bad_input")
    record(edit, result)
    assert executed()
    record(dict(edit, retry=False), result)
    assert not executed()
    row["trace_id"] = "other"
    with pytest.raises(ValueError, match="回执错配"):
        executed()


def test_edit_trigger_without_retry_counts_only_as_an_attempt() -> None:
    rows, audit = fixture()
    event = dict(
        case_id=rows[0]["case_id"],
        repeat=1,
        action="edit_recovery",
        policy="a" * 16,
        executed=False,
    )
    audit.update(
        verified_actions=[event],
        edits=dict(triggered_trials=1, retries=0),
        versions={"on": {"edit_recovery": "a" * 64}},
    )
    verdict = run(rows, audit)
    assert verdict["intervention"]["registered_triggers"] == 1
    assert verdict["intervention"]["executed_sessions"] == 0
    assert not verdict["prospectively_selected"]


def test_dynamic_failures_are_counted_once_per_session_and_matched_by_kind() -> None:
    rows, audit = fixture()
    for index, seq in [(2, [7]), (5, [11, 13]), (11, [2, 4])]:
        rows[index]["checks"].extend(
            dict(id=f"validator_opening_hours_{i}", tier="hard", outcome="fail") for i in seq
        )
    rows[5]["checks"].append(dict(id="edit-goal-replace", tier="hard", outcome="fail"))
    report = run(rows, audit)["incremental"]
    assert not report["declared_regressions"]
    assert [(x["check"], x["failed_after"]) for x in report["dynamic_regressions"]] == [
        ("edit-goal-replace", 1),
        ("validator_opening_hours", 1),
    ]
    assert all(x["before"] == x["after"] == 2 for x in report["successes_by_journey"])


def test_cannot_reopen_an_archived_batch_with_the_new_thresholds() -> None:
    rows, audit = fixture()
    audit["protocol"] = PILOT.protocol
    with pytest.raises(ValueError, match="冻结批次"):
        run(rows, audit)
    result = run(rows, audit, True)
    assert not result["incremental"]["retain_for_independent_review"]
    assert not result["prospectively_selected"]


@pytest.mark.parametrize("arm", ["off", "on"])
def test_recovered_turn_sensitivity_does_not_rescore_or_blanket_veto(arm: str) -> None:
    rows, audit = fixture()
    for r in rows:
        r["turns"][0]["latency_s"] = 10.0
    candidate = rows[5]
    candidate.update(success=True, first_pass=True)
    candidate["flags"]["hard_pass"] = True
    bad = candidate if arm == "on" else rows[0]
    bad["turns"].insert(
        0, dict(bad["turns"][0], status="failed", error_code="blocked", answer="稍后再试")
    )
    report = run(rows, audit)
    assert report["arms"]["on"]["success"] == 5
    assert report["arms"][arm]["success_after_abnormal_turn"] == 1
    assert report["prospectively_selected"] is (arm == "off")
    if arm == "on":
        assert "depends_on_incomplete_success" in report["incremental"]["blocks"]
        rows[-1].update(success=True, first_pass=True)
        rows[-1]["flags"]["hard_pass"] = True
        assert run(rows, audit)["prospectively_selected"]


def test_party_opportunity_requires_a_real_utterance_in_target_session() -> None:
    from dataclasses import replace
    from datetime import UTC, datetime

    from backend.domain.travel_request import TravelRequest
    from eval.v3.facts import Snapshot
    from eval.v3.score import CardObs, Observation, TurnObs
    from eval.v3.session_acceptance import party_observation

    t = TurnObs(
        index=1,
        user="A",
        session_id="a",
        run_id="a",
        status="completed",
        error_code=None,
        answer="好",
        created_at=datetime.now(UTC),
        finished_at=None,
        user_text="我没小孩。",
    )
    b = replace(t, user="B", session_id="b", user_text="明天去京都。")
    assert not party_observation(Observation(turns=(t, b)), [])["declared"]
    assert not party_observation(Observation(turns=(t, replace(b, user="A"))), [])["declared"]
    assert not party_observation(Observation(turns=(b,)), [])["declared"]
    assert not party_observation(Observation(), [])["declared"]
    target = replace(b, user_text="京都两天，一个人，一间房，没小孩，坐公共交通。")
    again = replace(target, cards=(CardObs("trip_ask", ("children",)),))
    r = party_observation(
        Observation(
            turns=(t, b, target, again), final_snapshot=Snapshot(TravelRequest(child_ages=()))
        ),
        [{"stop_reason": "max_tokens"}, {"stop_reason": "end_turn"}, {}],
    )
    assert r == dict(
        declared=True,
        children_cards_after_declaration=1,
        final_no_children=True,
        max_tokens_stops=1,
        missing_stop_reason=1,
        observed_requests=3,
    )


def test_missing_memory_call_does_not_hide_behind_a_completed_model_turn() -> None:
    from scripts.live.session_pilot import require_memory

    row: Row = dict(
        memory_unavailable=0,
        memory_responses=2,
        memory_expected=2,
        memory_requests=2,
        requests=6,
        party_observation=dict(observed_requests=4),
    )
    require_memory(row)
    for update in (
        dict(memory_unavailable=1),
        dict(memory_responses=0),
        dict(memory_expected=5),
        dict(memory_requests=1),
        dict(requests=7),
        dict(requests=5),
    ):
        with pytest.raises(ValueError, match="记忆抽取"):
            require_memory({**row, **update})
