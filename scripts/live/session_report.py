"""从已冻结的三批对照旁列 session-v1，不调用供应商，也不修改旧报告。"""

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.providers.claude_agent.budget import Budget
from backend.providers.claude_agent.live import phase2_checkout_root
from backend.tools.contracts import CONCURRENT_READS
from eval.v3.business_report import load_rows
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT, V3Case
from eval.v3.session_acceptance import ACTION_POLICY, PROTOCOL, screen
from scripts.live.edit_program_report import stage_events
from scripts.live.triangle import FOLLOWUP, PILOT, RELIABILITY
from scripts.live.triangle_report import audit

type Row = dict[str, Any]


def _intake_receipt(events: list[Row], event: Row) -> bool:
    """只认同进程内包围当前补写的唯一更新回执。并发只读工具不参与匹配。"""
    fields = event.get("fields")
    allowed = ("child_ages", "start_date", "end_date", "rooms")
    if (
        event.get("written") is not True
        or not isinstance(fields, list)
        or not fields
        or any(field not in allowed for field in fields)
    ):
        return False
    return _successful_call(events, event, "update_travel_request")


def _successful_call(events: list[Row], event: Row, tool: str) -> bool:
    seen: set[int] = set()
    pending: int | None = None
    recovery: Row | None = None
    matched = False
    for row in events:
        if row["ev"] == event["ev"]:
            if pending is None or recovery is not None:
                return False
            recovery = row
        elif row["ev"] in {"tool_start", "tool_end"} and row.get("name") == tool:
            index = row.get("call_index")
            if type(index) is not int or index < 1:
                return False
            if row["ev"] == "tool_start":
                if pending is not None or index in seen:
                    return False
                seen.add(index)
                pending = index
            else:
                if pending != index:
                    return False
                # 两次补写的字段可能完全相同，按日志中的具体事件区分。
                if recovery is event:
                    matched = "code" in row and row["code"] is None
                pending = None
                recovery = None
    return matched


def _eligible(events: list[Row], event: Row) -> bool:
    expected = "link_inspected" if event["ev"] == "revision_relinked" else "party_inspected"

    stream = [
        entry
        for entry in events
        if not (entry["ev"] in {"tool_start", "tool_end"} and entry.get("name") in CONCURRENT_READS)
    ]
    for i, e in enumerate(stream):
        if e is event:
            if not i:
                return False
            pre = stream[i - 1]
            return bool(
                pre["ev"] == expected
                and pre.get("eligible") is True
                and pre.get("policy") == e.get("policy")
            )
    return False


def _issuer(events: list[Row], event: Row) -> bool:
    # 版本凭证只能来自紧邻的同进程成功写入，不接受跨越拒绝或缓存的旁证。
    tools = []
    for row in events:
        if row is event:
            break
        if row["ev"] in ("tool_start", "tool_end") and row.get("name") not in CONCURRENT_READS:
            tools.append(row)
    if len(tools) < 3:
        return False
    start, end, flow = tools[-3:]
    index = start.get("call_index")
    return (
        start["ev"] == "tool_start"
        and end["ev"] == "tool_end"
        and start.get("name") == end.get("name") == "update_travel_request"
        and "code" in end
        and end["code"] is None
        and type(index) is int
        and index > 0
        and end.get("call_index") == index
        and flow["ev"] == "tool_start"
        and flow.get("name") == "update_conversation_state"
        and flow.get("call_index") == index + 1
    )


def _proof(events: list[Row], event: Row) -> bool:
    name = event["ev"]
    if name == "revision_relinked":
        return (
            event.get("accepted") is True
            and type(event.get("source_revision")) is int
            and type(event.get("target_revision")) is int
            and event.get("source_revision") == 0
            and event.get("target_revision") == 1
            and _issuer(events, event)
            and _successful_call(events, event, "update_conversation_state")
        )
    if name == "intake_recovery":
        return _intake_receipt(events, event)
    if name in {"visit_registration", "party_recovery", "party_clause"}:
        return event.get("written") is True
    if name == "visit_correction":
        return event.get("changed") is True
    if name == "edit_recovery":
        # stage_events 另外核验后续暂存回执。发生失败的真实重试也计为执行。
        return event.get("retry") is True
    if name == "receipt_only":
        return (
            any(e["ev"] == "worker_end" and e["status"] == "success" for e in events)
            and any(e["ev"] == "sdk_result" and e["subtype"] == "success" for e in events)
            and not any(e["ev"] == "tool_start" for e in events)
        )
    # 这两个事件分别在非空展示成功和实际阻止查询后发出。
    return name in {"lookup_stopped", "followup_shown"}


def model_receipts(directory: Path, arm: str = "on") -> dict[str, str]:
    """把工作进程的短标识绑定到已核验的模型回执。只在本机内存中保留。"""
    owners: dict[str, str] = {}
    unique: dict[str, str] = {}
    for f in (directory / arm / "traces").rglob("*.jsonl"):
        with f.open(encoding="utf-8") as stream:
            for line in stream:
                span = json.loads(line)
                if span["name"] != "gen_ai.chat":
                    continue
                a = span["attributes"]
                if (
                    a.get("http.response.status_code") != 200
                    or a.get("travel.response_complete") is not True
                ):
                    continue
                run = a["travel.run_id"]
                label = run[:8]
                trace = span["context"]["trace_id"].removeprefix("0x")
                if unique.setdefault(label, run) != run or owners.setdefault(label, trace) != trace:
                    raise ValueError("工作进程标识不唯一")
    return owners


def verified_actions(path: Path, rows: list[Row], versions: dict[str, str]) -> list[Row]:
    """读冻结的日志流，逐事件复核试次、进程、策略与实际效果。禁止由试次成功倒推。"""
    receipts = model_receipts(path.with_name(path.name.replace("-live.log", "-paired")))
    pending: dict[str, list[Row]] = defaultdict(list)
    selected = []
    index = 0
    with path.open(encoding="utf-8") as src:
        for line in src:
            if line.startswith("TRACE "):
                event = json.loads(line[6:])
                if event["ev"] in {
                    *ACTION_POLICY,
                    "party_inspected",
                    "link_inspected",
                    "worker_start",
                    "sdk_result",
                    "worker_end",
                    "tool_start",
                    "tool_end",
                }:
                    pending[event["run"]].append(event)
            if not line.startswith("TRIAL "):
                continue
            if index >= len(rows):
                raise ValueError("超出登记试次")
            row = rows[index]
            index += 1
            if line.split()[1:6] != [
                str(index),
                row["arm"],
                row["case_id"],
                str(row["repeat"]),
                row["status"],
            ]:
                raise ValueError("策略证据与已审计试次不符")
            for run, events in pending.items():
                hits = [e for e in events if e["ev"] in ACTION_POLICY]
                if not hits:
                    continue
                if row["arm"] != "on" or sum(e["ev"] == "worker_start" for e in events) != 1:
                    raise ValueError("策略串组或缺少唯一进程")
                if any(e["ev"] == "intake_recovery" for e in hits) and run not in receipts:
                    raise ValueError("本次写入缺少工作进程对应的模型回执")
                if run in receipts and receipts[run] != row["trace_id"]:
                    raise ValueError("执行进程与对话模型回执错配")
                stage_events(events)
                for e in hits:
                    tag = ACTION_POLICY[e["ev"]]
                    if tag not in versions or e.get("policy") != versions[tag][:16]:
                        raise ValueError("策略未登记或版本不符")
                    if "revision_link" in versions and (
                        run not in receipts
                        or not _eligible(events, e)
                        or (
                            e["ev"] == "party_recovery"
                            and not _successful_call(events, e, "update_travel_request")
                        )
                    ):
                        raise ValueError("策略执行与工具或模型回执不匹配")
                    selected.append(
                        dict(
                            case_id=row["case_id"],
                            repeat=row["repeat"],
                            action=e["ev"],
                            policy=e["policy"],
                            executed=run in receipts and _proof(events, e),
                        )
                    )
            pending.clear()
    if pending or index != len(rows):
        raise ValueError("日志未完整配对")
    return selected


def assess_logged(directory: Path, cases: list[V3Case], report: Row, *, retrospective: bool) -> Row:
    """两种统计入口共用，调用前已复核账本、模型、冻结清单、判分与配对。"""
    if file_hash(directory / "trials.jsonl") != report["trials_sha256"]:
        raise ValueError("试次与核账结果不一致")
    rows = load_rows(directory)
    log = directory.with_name(directory.name.replace("-paired", "-live.log"))
    evidence = verified_actions(log, rows, report["versions"]["on"])
    return screen(rows, cases, dict(report, verified_actions=evidence), retrospective=retrospective)


def retrospective() -> dict[str, Any]:
    root = phase2_checkout_root(ROOT) / ".cache"
    budget = Budget(
        root / "model-budget/phase2-deepseek.jsonl",
        root / "m02-protocol/ledger.jsonl",
        Decimal(0),
        phase2=True,
    )
    outputs = {}
    seen: set[str | None] = set()
    for batch, filename in (
        (PILOT, "pilot12"),
        (FOLLOWUP, "handoff12"),
        (RELIABILITY, "reliability18"),
    ):
        cases = batch.cases()
        if seen.intersection(c.seed_id for c in cases):
            raise ValueError("旅程重复")
        seen.update(c.seed_id for c in cases)
        report = audit(batch.output, budget, batch=batch)
        approved = json.loads(
            (ROOT / "docs/phase2/evidence/monthly" / f"{filename}.json").read_bytes()
        )
        if report != approved:
            raise ValueError("原冻结证据不一致")
        outputs[batch.protocol] = assess_logged(batch.output, cases, report, retrospective=True)
    return dict(protocol=PROTOCOL, distinct_journeys=len(seen), cohorts=outputs)


if __name__ == "__main__":
    print(
        json.dumps(retrospective(), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
    )
