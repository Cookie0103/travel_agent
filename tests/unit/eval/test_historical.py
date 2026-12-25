"""P-335 检查历史版本配对、真实回执和成绩归因。无网络。"""

import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from backend.providers.claude_agent.budget import GRANT, Budget, Entry
from eval.core.report import distribution
from eval.v3.business_report import read_traces, reviewed_rows
from eval.v3.business_report import schedule as pairs
from eval.v3.business_suite import LOCK_SHA, locked
from eval.v3.cases import ROOT
from eval.v3.historical import ARMS, EXPOSED, REVISIONS, draw, group, schedule
from eval.v3.score import SCORING_VERSION
from scripts.live import historical_incident as incident
from scripts.live.historical_incident import verify_costs
from scripts.live.historical_pair import compare_registration, verify_trees
from scripts.live.historical_report import (
    bounds,
    clean_pairs,
    field_failures,
    interactions,
    summarize,
)
from scripts.live.historical_snapshot import PINNED
from tests.unit.eval.test_business_report import samples

type Row = dict[str, Any]


def test_sample_has_no_seen_family_and_balanced_order() -> None:
    cases = draw()
    seen = {c.seed_id for c in locked(False, sample=True)}
    seen.update(c.seed_id for c in locked(False) if c.case_id in EXPOSED)
    seeds = {c.seed_id for c in cases}
    assert len(seeds) == len(cases) == 36
    assert not seeds & seen
    assert Counter(map(group, cases)) == dict(
        plan=7, long=4, hotel=4, change=4, clarify=4, edit=3, weather=3, fault=3, memory=2, safety=2
    )
    order = schedule(cases)
    assert order == [(arm, case.case_id, i) for arm, case, i in pairs(draw(), ARMS)]
    assert len(set(order)) == len(order) == 216
    assert Counter(x[0] for x in order[::6]) == dict.fromkeys(ARMS, 18)
    assert Counter(x[0] for x in order[::2]) == dict.fromkeys(ARMS, 54)


def test_only_registered_trees_can_be_compared() -> None:
    state = {arm: PINNED[rev] for arm, rev in REVISIONS.items()}
    verify_trees({"trees": state})
    state[ARMS[0]] = state[ARMS[1]]
    with pytest.raises(ValueError):
        verify_trees({"trees": state})


def fixture_rows() -> list[Row]:
    rows = samples()
    for r, (arm, _, _) in zip(rows, pairs(locked(True)[:2], ARMS), strict=True):
        r["arm"] = arm
    return rows


def test_paired_task_statistics_do_not_credit_late_rescue_as_first_pass() -> None:
    rows = fixture_rows()
    reviewed_rows(locked(True)[:2], rows, [0, "0"], SCORING_VERSION, arms=ARMS)
    for r in rows:
        if r["arm"] == ARMS[1] and r["trial"] == 1:
            r["first_pass"] = False
    final = summarize(rows, "success")
    assert final["pass_at_3"]["denominator"] == 2
    assert final["pass_at_3"]["counts"] == {ARMS[0]: 1, ARMS[1]: 2}
    assert final["pass_power_3"]["counts"] == dict.fromkeys(ARMS, 1)
    assert final["single"]["denominator"] == 6
    assert final["single"]["counts"] == {ARMS[0]: 3, ARMS[1]: 4}
    early = summarize(rows, "first_pass")
    assert early["pass_at_3"]["counts"] == dict.fromkeys(ARMS, 1)
    assert early["pass_power_3"]["counts"] == {ARMS[0]: 1, ARMS[1]: 0}
    with pytest.raises(ValueError):
        summarize(rows[1:], "success")


def test_missing_or_misordered_history_is_not_a_full_run() -> None:
    rows = fixture_rows()
    for invalid in (rows[:-1], [rows[1], rows[0], *rows[2:]]):
        with pytest.raises(ValueError):
            reviewed_rows(locked(True)[:2], invalid, [0, "0"], SCORING_VERSION, arms=ARMS)


def test_wrong_revision_for_one_arm_is_rejected(tmp_path: Path) -> None:
    rows = fixture_rows()[:2]
    for r in rows:
        path = tmp_path / r["arm"] / "traces"
        path.mkdir(parents=True)
        a = {
            "langfuse.trace.metadata.eval_case_id": r["case_id"],
            "langfuse.trace.metadata.eval_trial": r["trial"],
            "langfuse.trace.metadata.git_sha": REVISIONS[r["arm"]],
            "travel.provider": "deepseek",
            "gen_ai.request.model": "deepseek-flash",
            "travel.sdk_version": "sdk",
            "travel.cli_version": "cli",
            "http.response.status_code": 200,
            "travel.response_complete": True,
            "travel.run_id": "run",
        }
        span = dict(
            name="gen_ai.chat", attributes=a, context=dict(trace_id=r["trace_id"], span_id="span")
        )
        (path / "data.jsonl").write_text(json.dumps(span), encoding="utf-8")
    assert read_traces(tmp_path, rows, REVISIONS)["trials_with_http_200"] == 2
    with pytest.raises(ValueError):
        read_traces(tmp_path, rows, dict.fromkeys(ARMS, REVISIONS[ARMS[0]]))


def test_cost_checks_each_request_boundary(tmp_path: Path) -> None:
    b = Budget(tmp_path / "log", tmp_path / "legacy", Decimal(0), phase2=True)
    for i in (1, 2, 3):
        b.append(Entry(GRANT, str(i), "attempt", "2026-12-24", str(i), "CNY"))
    rows = [dict(requests=1, ledger_after="3"), dict(requests=1, ledger_after="6")]
    assert verify_costs(rows, [1, "1"], b) == "5"
    with pytest.raises(ValueError):
        verify_costs(rows, [1, "0"], b)
    rows[0]["ledger_after"] = "4"
    with pytest.raises(ValueError):
        verify_costs(rows, [1, "1"], b)


def test_only_a_same_turn_retry_can_get_credit(tmp_path: Path) -> None:
    path = tmp_path / "live.log"
    row = dict(
        arm=ARMS[1],
        case_id="q",
        repeat=1,
        status="passed",
        success=True,
        first_pass=False,
        conditional_reply_predicates=[["tail:card"]],
    )
    events: list[Row] = [
        dict(ev="worker_start"),
        dict(ev="edit_recovery", retry=True, policy="version"),
        dict(ev="tool_end", name="stage_plan_change", code="validation"),
        dict(ev="tool_end", name="stage_plan_change", code=None),
    ]

    def write() -> None:
        path.write_text(
            "".join("TRACE " + json.dumps(dict(run="r", **e)) + "\n" for e in events)
            + "TRIAL 1 current q 1 passed\n",
            encoding="utf-8",
        )

    write()
    assert interactions([row], path, "version") == dict(
        stage_calls=2,
        events=1,
        retries=1,
        accepted=0,
        triggered_trials=1,
        passed_after_event=1,
        passed_with_accepted_retry=0,
    )
    with pytest.raises(ValueError):
        interactions([row], path, "other")
    row["first_pass"] = True
    with pytest.raises(ValueError):
        interactions([row], path, "version")
    row["first_pass"] = False
    events.pop(0)
    write()
    with pytest.raises(ValueError):
        interactions([row], path, "version")


def test_unknown_status_changes_bounds_without_inventing_a_success_or_failure() -> None:
    rows = fixture_rows()
    rows[0]["success"] = None
    assert len(clean_pairs(rows)) == 6
    both = bounds(rows, "success")
    assert both[ARMS[0]] == dict(pass_at_3=[1, 1], pass_power_3=[0, 1], single=[2, 3])
    assert both[ARMS[1]] == dict(pass_at_3=[2, 2], pass_power_3=[1, 1], single=[4, 4])
    assert rows[0]["success"] is None
    with pytest.raises(ValueError):
        bounds(rows[1:], "success")


def test_resume_rejects_swapped_tree_or_checkout() -> None:
    registered = {arm: PINNED[rev] for arm, rev in REVISIONS.items()}
    old = dict(trees=registered, checkout="original")
    now = dict(trees={**registered, ARMS[0]: incident.PATCHED}, checkout="original")
    compare_registration(old, now, True)
    compare_registration(now, now, False)
    for bad in (
        old,
        dict(now, checkout="moved"),
        dict(now, trees={**registered, ARMS[1]: "other"}),
    ):
        with pytest.raises(ValueError):
            compare_registration(old, bad, True)
    with pytest.raises(ValueError):
        compare_registration(old, now, False)


def test_only_a_verified_incident_can_split_the_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = locked(True)[:2] * 8
    monkeypatch.setattr(incident, "draw", lambda: tasks)
    rows = [r for _ in range(8) for r in fixture_rows()]
    for i, r in enumerate(rows, 1):
        r.update(trace_id=f"id{i}", ledger_after=str(i))
    marker = {**rows[incident.INDEX], "success": None, "first_pass": None, "status": "error"}
    monkeypatch.setattr(incident, "receipt", lambda _: marker)
    rows[incident.INDEX] = marker.copy()
    assert incident.review_history(tmp_path, rows, [0, "0"])
    assert incident.review_history(tmp_path, rows[:93], [0, "0"], partial=True)
    with pytest.raises(ValueError):
        incident.review_history(tmp_path, rows[:93], [0, "0"])
    for idx, key, value in (
        (91, "cost_cny", "0.1"),
        (92, "success", True),
        (94, "cost_cny", "3"),
        (95, "trace_id", "id1"),
    ):
        damaged = [r.copy() for r in rows]
        damaged[idx][key] = value
        with pytest.raises(ValueError):
            incident.review_history(tmp_path, damaged, [0, "0"])


def test_redacted_history_recomputes_scores_intervals_delays_and_costs() -> None:
    archive = ROOT / "docs/phase2/evidence/history36.json"
    data = json.loads(archive.read_bytes())
    rows = data["trials"]
    assert len(rows) == data["executed"] == data["provider"]["trials_with_http_200"] == 216
    assert [(r["arm"], r["case_id"], r["repeat"]) for r in rows] == schedule(draw())
    assert data["revisions"] == REVISIONS and data["suite_sha256"] == LOCK_SHA
    assert [i for i, r in enumerate(rows) if r["success"] is None] == [incident.INDEX]
    assert sum(Decimal(r["cost_cny"]) for r in rows) == Decimal(data["ledger_cny"])
    assert sum(r["requests"] for r in rows) == data["ledger_requests"]
    assert bounds(rows, "success") == data["full_sample_count_bounds"]
    assert bounds(rows, "first_pass") == data["full_sample_without_tail_or_replay_bounds"]
    complete = clean_pairs(rows)
    assert len(complete) == data["paired_trials"] == 210
    assert data["request_field_failures"] == field_failures(draw(), complete)
    assert data["final"] == summarize(complete, "success")
    assert data["without_tail_or_replay"] == summarize(complete, "first_pass")
    for arm in ARMS:
        selected = [r for r in complete if r["arm"] == arm]
        scores = data["arms"][arm]
        assert scores["turn_s"] == distribution([v for r in selected for v in r["turn_s"]])
        assert scores["failed_hard_checks"] == Counter(
            k for r in selected for k in r["failed_checks"]
        )
        assert scores["passed_trials"] == sum(r["success"] for r in selected)
        for key, fn in (("pass_at_3", any), ("pass_power_3", all)):
            count = sum(fn(pair[arm]) for pair in data["outcomes"].values())
            assert count == data["final"][key]["counts"][arm]
            assert scores[key] == count / 35
    fields = set(
        "case_id arm repeat status success first_pass infra_error cost_cny "
        "requests total_s card_clicks form_submissions turn_s failed_checks".split()
    )
    assert all(set(r) == fields for r in rows)
