"""合成 MCP 工具往返与同一用户轮的真实业务事件，离线核对回执。"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from backend.domain.execution import BusinessResult, RunContext, RuntimeEvent
from backend.providers.claude_agent.feedback_receipts import FeedbackReceipts
from backend.providers.claude_agent.response import travel_call_ids
from backend.tools.contracts import ToolResult
from backend.tools.fencing import fence_payload
from eval.v3.feedback_delivery import BlindDeliveryCounts, delivery_counts, trial_deliveries


def test_only_confirmed_current_tool_and_frozen_instruction_count_once() -> None:
    accepted = datetime.now(UTC)
    signal, text = "day_below_minimum", "增加一天中的不同地点"
    receipts = FeedbackReceipts({signal: text})
    feedback = {"todos": {signal: ["12 月 10 日"]}, "hints": {signal: text}}
    payload = json.dumps(fence_payload(ToolResult({}, draft_feedback=feedback).payload()))
    result = {
        "type": "tool_result",
        "tool_use_id": "a",
        "content": [{"type": "text", "text": payload}],
    }
    response = (
        "data: "
        + json.dumps(
            {
                "type": "content_block_start",
                "content_block": {
                    "type": "tool_use",
                    "name": "mcp__travel__stage_plan_change",
                    "id": "a",
                },
            }
        )
        + "\n"
    ).encode()
    request = json.dumps({"messages": [{"role": "user", "content": [result]}]}).encode()
    assert receipts.accepted(request, accepted) == {}
    receipts.calls.update(travel_call_ids(response))
    facts_only = FeedbackReceipts({}, calls=set(receipts.calls))
    facts_result = {
        **result,
        "content": json.dumps(
            {
                "draft_feedback": {
                    "todos": {signal: ["12 月 10 日"], "private-key": ["private text"]}
                }
            }
        ),
    }
    facts_request = json.dumps({"messages": [{"role": "user", "content": [facts_result]}]}).encode()
    assert facts_only.accepted(facts_request, accepted) == {"fact:" + signal: accepted.isoformat()}
    assert facts_only.accepted(facts_request, accepted) == {}
    assert receipts.accepted(facts_request, accepted) == {}
    wrong = json.dumps(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": payload},
                        {**result, "tool_use_id": "unrelated"},
                        {**result, "content": payload.replace(json.dumps(text)[1:-1], "changed")},
                    ],
                }
            ]
        }
    ).encode()
    assert receipts.accepted(wrong, accepted) == {}
    assert receipts.accepted(request, accepted) == {signal: accepted.isoformat()}
    assert receipts.accepted(request, accepted) == {}


def test_restage_requires_a_new_attempt_in_this_turn_and_a_committed_draft() -> None:
    at = datetime.now(UTC)
    old, new = uuid4(), uuid4()
    run = RunContext(uuid4())
    result = BusinessResult(
        "draft_staged", draft_id=uuid4(), plan_id=uuid4(), validation_status="partial"
    )
    events = [
        RuntimeEvent(
            run,
            "tool_started",
            tool_name="stage_plan_change",
            tool_call_id=old,
            occurred_at=at - timedelta(seconds=1),
        ),
        RuntimeEvent(
            run,
            "tool_finished",
            tool_name="stage_plan_change",
            tool_call_id=old,
            occurred_at=at + timedelta(seconds=1),
            business_result=result,
        ),
        RuntimeEvent(
            run,
            "tool_started",
            tool_name="stage_plan_change",
            tool_call_id=new,
            occurred_at=at + timedelta(seconds=2),
        ),
        RuntimeEvent(
            run,
            "tool_finished",
            tool_name="stage_plan_change",
            tool_call_id=new,
            occurred_at=at + timedelta(seconds=3),
            business_result=result,
        ),
    ]
    req = [{"feedback_received": {"repeated_place": at.isoformat()}}]
    failed = delivery_counts(req, events[:3])
    ok = delivery_counts(req, events)
    assert failed["repeated_place"] == {
        "delivered": 1,
        "restage_attempted": 1,
        "restage_succeeded": 0,
        "restage_different_id": 0,
    }
    assert trial_deliveries([ok, failed, {}]) == {
        "repeated_place": {
            "delivered": 2,
            "restage_attempted": 2,
            "restage_succeeded": 1,
            "restage_different_id": 0,
        }
    }


def test_blind_counts_only_publish_aggregate_once_after_committed_row(tmp_path: Path) -> None:
    counts = BlindDeliveryCounts(tmp_path)
    line = '{"case_id":"public-fixture-id","trial":1}\n'
    receipt = {
        "expected_turns": 1,
        "observed_turns": 1,
        "signals": {"repeated_place": {"delivered": 1}},
    }
    counts.prepare("示例类别", receipt, line)
    counts.recover()
    assert not counts.total.exists()
    counts.prepare("示例类别", receipt, line)
    counts.log.write_text(line, encoding="utf-8")
    counts.recover()
    counts.recover()
    assert json.loads(counts.total.read_bytes()) == {"示例类别": {**receipt, "trials": 1}}
    assert not counts.pending.exists()


def test_final_blind_schedule_alternates_versions_on_complete_passes() -> None:
    from eval.v3.phase2_split import frozen_cases
    from eval.v3.run import trial_batches

    examples = frozen_cases("reflection")[:2]
    order = [(c.case_id, i) for group in trial_batches(examples, 2, by_pass=True) for c, i in group]
    a, b = [c.case_id for c in examples]
    assert order == [(a, 1), (b, 1), (a, 2), (b, 2)]
