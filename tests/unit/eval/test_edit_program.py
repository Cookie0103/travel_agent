"""跨代学习必须由重放产生。验证不得面对相同前缀时预知第二次查路结果。"""

import asyncio
import json

import pytest

from backend.tools.skill_config import SkillConfig
from eval.evolve.edit_program import BASE, MANUAL, changing, evaluate, experiment, score
from eval.v3.cases import ROOT
from scripts.live.edit_program import Row, candidate, schedule, summary


def test_search_reproduces_frozen_candidate_and_recovers_from_wrong_stop() -> None:
    archived = json.loads(
        (ROOT / "docs/phase2/evolution/edit-program/v3.json").read_text(encoding="utf-8")
    )
    assert json.loads(json.dumps(asyncio.run(experiment()))) == archived
    assert archived["groups"]["unseen_change"]["v2"]["losses"] > 0
    assert not archived["fallback"] and not archived["approved_for_production"]
    program = candidate()
    assert program != MANUAL and program != BASE
    assert len({str(SkillConfig(edit_recovery=x).versions()) for x in (None, MANUAL, program)}) == 3
    pairs = changing(9900, 3)
    observed = asyncio.run(evaluate(program, pairs))
    for a, b in zip(observed[::2], observed[1::2], strict=True):
        assert a.result.steps == b.result.steps and a.passed and not b.passed
    assert score(observed).successes == score(asyncio.run(evaluate(MANUAL, pairs))).successes


def test_edit_candidate_volume() -> None:
    """归档保留淘汰者。只有选中子代时才加一，保留父代的轮次也计算实际尝试。"""
    from eval.evolve.policy import policy

    archived = json.loads((ROOT / "docs/phase2/evolution/edit-program/v3.json").read_bytes())
    rounds = archived["generations"] + archived["correction"]
    evaluated = []
    updates = 0
    for row in rounds:
        ids = [item["id"] for item in row["rejected"]]
        if row["selected"] != row["parent"]:
            ids.append(row["selected"])
            updates += 1
        assert len(set(ids)) == len(ids) and row["parent"] not in ids
        evaluated.append(ids)
    assert [len(ids) for ids in evaluated] == [28, 29, 34, 41, 38, 42, 48, 44]
    assert sum(map(len, evaluated)) == 304
    assert len({version for ids in evaluated for version in ids}) == 242 and updates == 6
    assert candidate() == policy().edit_recovery


def test_no_reporting_partial_reordered_or_duplicate_rows() -> None:
    assert len(set(schedule())) == 36
    groups: list[list[Row]] = [
        [],
        [{}],
        [{"case_id": "unseen"}] * 24,
        [{"case_id": "unseen", "repeat": 1, "arm": "other"}] * 18,
    ]
    for rows in groups:
        with pytest.raises(ValueError):
            summary(rows)


def test_reject_contradiction_and_require_place_identity() -> None:
    from scripts.live.edit_program import answer_consistent, same_destination
    from tests.unit.domain.test_itinerary import place

    source = place()
    assert same_destination(source, source.model_copy())
    for delta in ({"city": "柏林"}, {"name": "别的园区"}, {"place_id": "different"}):
        assert not same_destination(source, source.model_copy(update=delta))
    assert not answer_consistent("帮你换好了，其他安排不变", False)
    assert not answer_consistent("未能更换。", True)
    assert answer_consistent("步行赶不上。给你保留原稿。", False)
    for denial in ("没换，原计划不变。", "赶不上，所以保留原稿。", "原安排保持不变。"):
        assert not answer_consistent(denial, True)
    assert answer_consistent("已换成奈良公园，酒店未改，其他安排不变。", True)


def test_audit_rejects_unsafe_success_incomplete_receipts_and_duplicate_requests() -> None:
    from decimal import Decimal

    from scripts.live.edit_program_report import receipt, validate_row

    row: Row = dict(
        proof=True,
        exact=True,
        retained=False,
        statement=True,
        shown=True,
        changed=True,
        scoped=True,
        routes=True,
        too_far=False,
        stable=True,
        orders_unchanged=True,
        seconds=10.0,
        source="osm",
        expected="edit",
        arm="engineering",
        status="passed",
        run="run-a",
        case_id="edit-test",
        repeat=1,
        requests=1,
        model_calls=1,
        cost="0.034",
        turn_status="completed",
        error=None,
        delta=[[], ["place_evidence_id", "route_evidence_id"], ["route_evidence_id"]],
    )
    validate_row(row, "edit", "osm")
    incident = {
        **row,
        "stable": False,
        "changed": False,
        "retained": True,
        "status": "failed",
        "delta": [],
        "scoped": False,
        "shown": False,
        "exact": False,
        "routes": False,
    }
    with pytest.raises(ValueError):
        validate_row(incident, "edit", "osm")
    validate_row(incident, "edit", "osm", incident=True)
    for bad in (
        {"status": "passed"},
        {"stable": True},
        {"orders_unchanged": False},
        {"changed": True},
    ):
        with pytest.raises(ValueError):
            validate_row({**incident, **bad}, "edit", "osm", incident=True)
    for field in ("stable", "orders_unchanged", "exact", "statement", "scoped", "shown", "routes"):
        with pytest.raises(ValueError):
            validate_row({**row, field: False}, "edit", "osm")
    keep = {
        **row,
        "expected": "keep",
        "changed": False,
        "scoped": False,
        "routes": False,
        "retained": True,
        "too_far": True,
    }
    validate_row(keep, "keep", "osm")
    with pytest.raises(ValueError):
        validate_row({**keep, "too_far": False}, "keep", "osm")

    def span(name: str) -> Row:
        return dict(
            name=name,
            context={"trace_id": "a", "span_id": name},
            attributes={
                "travel.run_id": "run-a",
                "travel.provider": "deepseek",
                "gen_ai.request.model": "deepseek-flash",
                "travel.sdk_version": "sdk",
                "travel.cli_version": "cli",
                "langfuse.trace.metadata.eval_case_id": "edit-test",
                "langfuse.trace.metadata.eval_trial": 1,
                "travel.run_accounted_cny": str(Decimal("0.034")),
                "travel.status": "completed",
                "travel.http_attempts": 1,
                "travel.usage_complete": True,
                "http.response.status_code": 200,
                "travel.response_complete": True,
            },
        )

    sdk, chat = span("agent.sdk"), span("gen_ai.chat")
    assert receipt(row, [sdk, chat], set()) == ("sdk", "cli")
    for invalid in ([sdk], [sdk, chat, chat], [chat]):
        with pytest.raises(ValueError):
            receipt(row, invalid, set())
    for field, invalid_value in (
        ("travel.response_complete", False),
        ("travel.run_id", "unrelated"),
        ("http.response.status_code", 503),
    ):
        other = span("gen_ai.chat")
        other["attributes"][field] = invalid_value
        with pytest.raises(ValueError):
            receipt(row, [sdk, other], set())


def test_credit_only_the_stage_that_retried_successfully() -> None:
    from scripts.live.edit_program_report import stage_receipts

    repair: Row = {"ev": "edit_recovery", "retry": True}
    ok: Row = {"ev": "tool_end", "name": "stage_plan_change", "code": None}
    denied = {**ok, "code": "validation"}
    row: Row = {"changed": True, "stage_errors": ["validation"]}
    assert stage_receipts(row, [denied, repair, ok])[0]["accepted"]
    assert not stage_receipts(row, [repair, denied, ok])[0]["accepted"]
    for stream in ([ok, repair], [repair, ok], [denied, repair, repair, ok]):
        with pytest.raises(ValueError):
            stage_receipts(row, stream)


def test_revision_incident_requires_an_update_before_a_stale_stage() -> None:
    from scripts.live.edit_program_report import revision_incident

    write: Row = {"ev": "tool_end", "name": "update_travel_request", "code": None}
    conflict: Row = {
        "ev": "tool_end",
        "name": "stage_plan_change",
        "code": "conflict",
        "detail": ["revision_stale"],
    }
    assert revision_incident([write, conflict]) == "request_revision_changed_before_stage"
    for stream in (
        [write],
        [conflict, write],
        [write, {**conflict, "detail": []}],
        [{**write, "code": "blocked"}, conflict],
    ):
        with pytest.raises(ValueError):
            revision_incident(stream)


def test_archived_incident_is_excluded_from_all_scores_without_losing_costs() -> None:
    from decimal import Decimal

    from eval.evolve.edit_program import version
    from scripts.live.edit_program_report import validate_row
    from tests.support.edit_seed import SCENES

    archive = json.loads((ROOT / "docs/phase2/evidence/edit-program.json").read_bytes())
    assert archive["protocol"] == "edit-prefix-v2" and archive["candidate"] == version(candidate())
    assert archive["interruption"] == "request_revision_changed_before_stage"
    assert (
        archive["executed"],
        archive["scheduled"],
        archive["scored_prefix"],
        archive["unscored"],
    ) == (33, 36, 18, 15)
    entries = archive["by_arm"]
    rows = {(r["case_id"], r["repeat"], r["arm"]): r for arm in entries for r in entries[arm]}
    ordered: list[Row] = []
    for i, n, arm in schedule()[: archive["executed"]]:
        scene = SCENES[i]
        item = rows[scene.case().case_id, n, arm]
        validate_row(
            item, "edit" if scene.allowed else "keep", scene.source, incident=len(ordered) == 32
        )
        ordered.append(item)
    assert len(rows) == sum(len(items) for items in entries.values()) == 33
    assert summary(ordered[:18]) == archive["complete_group_results"]
    with pytest.raises(ValueError):
        summary(ordered)
    assert (
        sum(r["requests"] for r in ordered) == archive["attempts"] == archive["completed_http_200"]
    )
    assert sum(Decimal(r["cost"]) for r in ordered) == Decimal(archive["cost"])
    assert (
        sum(
            any(e["accepted"] for e in r["recoveries"]) and r["status"] == "passed" and r["changed"]
            for r in ordered
        )
        == archive["delivered_after_retry"]
    )
