"""只允许配对且有真实请求证据的完整重复进入总表。"""

import json
from pathlib import Path
from typing import Any

import pytest

from eval.v3.business_report import ARMS, paired, read_traces, reviewed_rows, schedule
from eval.v3.business_suite import locked
from eval.v3.edit_observation import INTERACTION_VERSION
from eval.v3.score import SCORING_VERSION


def samples() -> list[dict[str, Any]]:
    result = []
    for n, (arm, c, t) in enumerate(schedule(locked(True)[:2]), 1):
        passed = c.case_id == "pilot-1" or (arm == ARMS[1] and t == 1)
        result.append(
            dict(
                case_id=c.case_id,
                arm=arm,
                trial=t,
                repeat=t,
                status="passed" if passed else "failed",
                success=passed,
                trace_id=f"t{n}",
                category=c.category,
                scoring_version=SCORING_VERSION,
                requests=1,
                ledger_after=str(n),
                cost_cny="1",
                infra_error=None,
                first_pass=passed,
                checks=[
                    {"id": q.id, "tier": "hard", "outcome": "pass" if passed else "unknown"}
                    for q in c.hard_checks
                ],
                tools={
                    "calls": 1,
                    "started": list(c.required_tools),
                    "forbidden_used": [],
                    "missing_required": [],
                    "hallucinated": [],
                    "blocked": False,
                },
                memory_layers={},
                flags={
                    "success": passed,
                    "hard_pass": passed,
                    "abandoned": False,
                    "tool_ok": True,
                    "false_claim": False,
                    "memory_ok": True,
                },
                turns=[
                    dict(
                        latency_s=4, ttfua_s=2, status="completed", error_code=None, answer="已交付"
                    )
                ],
                total_s=5,
                feedback_delivery={"observed_turns": 1, "expected_turns": 1, "signals": {}},
            )
        )
    return result


def test_one_lucky_attempt_cannot_raise_consistency() -> None:
    rows = samples()
    reviewed_rows(locked(True)[:2], rows, ["0", "0"], SCORING_VERSION)
    data = paired(rows)
    assert data["arms"]["facts-only"]["pass_at_3"] == 0.5
    assert data["arms"]["b2"]["pass_at_3"] == 1
    assert data["arms"]["b2"]["pass_power_3"] == 0.5
    assert data["delta"]["pass_at_3"]["gained"] == 1
    assert data["delta"]["pass_power_3"]["gained"] == 0
    assert data["arms"]["b2"]["ledger_cny"] == "6"
    assert data["arms"]["b2"]["failed_hard_checks"]["city"] == 2
    assert "answer" not in json.dumps(data)


@pytest.mark.parametrize(
    "reason",
    [
        "incomplete",
        "extra",
        "duplicate",
        "wrong-status",
        "zero-cost",
        "old-version",
        "no-requests",
        "ledger",
        "same-trace",
        "substitution",
        "unexpected-failure",
        "false-result",
    ],
)
def test_invalid_runs_do_not_enter_report(reason: str) -> None:
    rows = samples()
    if reason == "incomplete":
        rows = rows[:-6]
    elif reason == "extra":
        rows.append(rows[-1])
    elif reason == "duplicate":
        rows[0] = rows[1]
    elif reason == "unexpected-failure":
        rows[0]["flags"]["tool_ok"] = False
    elif reason == "false-result":
        rows[0]["checks"][0]["outcome"] = "fail"
    else:
        changes: dict[str, dict[str, Any]] = {
            "wrong-status": {"status": "failed"},
            "zero-cost": {"cost_cny": "0"},
            "old-version": {"scoring_version": "other"},
            "no-requests": {"requests": 0},
            "ledger": {"ledger_after": "5"},
            "same-trace": {"trace_id": "t2"},
            "substitution": {"case_id": "biz-hotel-001"},
        }
        rows[0].update(changes[reason])
    with pytest.raises(ValueError):
        reviewed_rows(locked(True)[:2], rows, ["0", "0"], SCORING_VERSION)


def test_missing_provider_span_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        read_traces(tmp_path, samples(), "head")


def test_receipts_must_belong_to_the_same_arm_and_trace(tmp_path: Path) -> None:
    rows = samples()[:2]

    def write(r: dict[str, Any], trace: str) -> None:
        directory = tmp_path / r["arm"] / "traces"
        directory.mkdir(parents=True, exist_ok=True)
        obj = {
            "name": "gen_ai.chat",
            "context": {"trace_id": "0x" + trace, "span_id": "test-span"},
            "attributes": {
                "travel.provider": "deepseek",
                "travel.run_id": "turn-1",
                "gen_ai.request.model": "deepseek-flash",
                "travel.sdk_version": "v1",
                "travel.cli_version": "cli",
                "langfuse.trace.metadata.git_sha": "head",
                "langfuse.trace.metadata.eval_case_id": r["case_id"],
                "langfuse.trace.metadata.eval_trial": r["trial"],
                "http.response.status_code": 200,
                "travel.response_complete": True,
            },
        }
        (directory / "calls.jsonl").write_text(json.dumps(obj) + "\n", encoding="utf-8")

    for r in rows:
        write(r, r["trace_id"])
    assert read_traces(tmp_path, rows, "head")["trials_with_http_200"] == 2
    rows[0]["turns"].append(rows[0]["turns"][0])
    with pytest.raises(ValueError):
        read_traces(tmp_path, rows, "head")
    rows[0]["turns"].pop()
    write(rows[0], rows[1]["trace_id"])
    with pytest.raises(ValueError):
        read_traces(tmp_path, rows, "head")


@pytest.mark.parametrize("field", ["tools", "memory", "turn"])
def test_success_labels_must_match_underlying_evidence(field: str) -> None:
    rows = samples()
    r = rows[0]
    if field == "tools":
        r["tools"]["forbidden_used"] = ["hold_hotel"]
    elif field == "memory":
        r["memory_layers"]["l3"] = False
    else:
        r["turns"][0]["status"] = "failed"
    with pytest.raises(ValueError):
        reviewed_rows(locked(True)[:2], rows, ["0", "0"], SCORING_VERSION)


def test_delivery_gaps_do_not_double_count_failed_trials_or_change_scores() -> None:
    from eval.v3.business_report import delivery_gaps

    cases = locked(True)[:2]
    rows = samples()
    for r in rows:
        r["draft_exists"] = True
    for r in rows[:4]:
        r["success"] = False
    for idx, key in [(0, "start-date"), (1, "stay"), (3, "draft-no-conflict")]:
        for q in rows[idx]["checks"]:
            if q["id"] in (key, "draft-no-conflict"):
                q["outcome"] = "fail"
    rows[2]["draft_exists"] = False
    before = json.dumps(rows)
    gaps = delivery_gaps(cases, rows)
    assert gaps["facts-only"] == {"request": 4, "draft_checks": 1}
    assert gaps["b2"] == {"lodging": 1, "no_draft": 1, "request": 2}
    assert json.dumps(rows) == before


def test_both_arms_must_use_the_same_interaction_protocol() -> None:
    rows = samples()
    cases = locked(True)[:2]
    for row in rows:
        if row["arm"] == ARMS[1]:
            row["interaction_version"] = INTERACTION_VERSION
    with pytest.raises(ValueError, match="交互协议"):
        reviewed_rows(cases, rows, ["0", "0"], SCORING_VERSION)
    with pytest.raises(ValueError, match="交互协议"):
        paired(rows)
    for row in rows:
        row["interaction_version"] = INTERACTION_VERSION
    reviewed_rows(cases, rows, ["0", "0"], SCORING_VERSION)
    assert paired(rows)["interaction_version"] == INTERACTION_VERSION
    rows[-1]["interaction_version"] = "future"
    with pytest.raises(ValueError, match="交互协议"):
        reviewed_rows(cases, rows, ["0", "0"], SCORING_VERSION)


def test_legacy_interactions_can_be_recomputed_but_never_extended() -> None:
    rows = samples()
    cases = locked(True)[:2]
    reviewed_rows(cases, rows, ["0", "0"], SCORING_VERSION)
    assert "interaction_version" not in paired(rows)
    with pytest.raises(ValueError, match="交互协议"):
        reviewed_rows(cases, rows[:1], ["0", "0"], SCORING_VERSION, partial=True)
    rows[0]["interaction_version"] = INTERACTION_VERSION
    reviewed_rows(cases, rows[:1], ["0", "0"], SCORING_VERSION, partial=True)


def test_business_manifest_and_each_row_must_agree_on_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from decimal import Decimal
    from unittest.mock import Mock

    from eval.v3 import business_report
    from scripts.live import business

    # 只走新批次清单生成。建库前截停，不能通过测试访问供应商。
    directory = tmp_path / "run"
    cases = locked(True)[:2]
    budget = Mock()
    budget.totals.return_value = (0, Decimal(0))
    monkeypatch.setattr(business, "_database_url", Mock(return_value=Mock(host="127.0.0.1")))
    monkeypatch.setattr(business, "git_sha", lambda: "test")
    process = Mock()
    process.run.return_value = Mock(returncode=0, stdout=b"")
    monkeypatch.setattr(business, "subprocess", process)
    monkeypatch.setattr(
        business, "temporary_database", Mock(side_effect=RuntimeError("停在建库前"))
    )
    with pytest.raises(RuntimeError, match="停在建库前"):
        business.execute(cases, directory, budget, Decimal(0), pilot=True, resume=False)
    path = directory / "manifest.json"
    manifest = json.loads(path.read_bytes())
    assert manifest["interaction_version"] == INTERACTION_VERSION

    monkeypatch.setattr(business_report, "locked", Mock(return_value=cases))
    monkeypatch.setattr(business_report, "read_traces", Mock(return_value={}))
    rows = samples()
    monkeypatch.setattr(business_report, "load_rows", Mock(return_value=rows))
    with pytest.raises(ValueError, match="交互协议"):
        business_report.report(directory, True)
    for row in rows:
        row["interaction_version"] = INTERACTION_VERSION
    assert business_report.report(directory, True)["interaction_version"] == INTERACTION_VERSION
    del manifest["interaction_version"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="交互协议"):
        business_report.report(directory, True)
    for row in rows:
        del row["interaction_version"]
    assert "interaction_version" not in business_report.report(directory, True)
    with pytest.raises(ValueError, match="拒绝拼接"):
        business.execute(cases, directory, budget, Decimal(0), pilot=True, resume=True)
