"""在原版退役批次上逐次核对真实失败与展示，估算联合动作的乐观上限。"""

import hashlib
import json
from collections import Counter
from itertools import pairwise
from pathlib import Path

from eval.evolve.receipt_replay import Events
from eval.v3.session_acceptance import _finished
from scripts.devtools.rsi_benchmark import Sessions, potential, targets
from scripts.devtools.rsi_history import blockers
from scripts.devtools.rsi_pairs import Row


def detailed(row: Row) -> set[str]:
    reasons = blockers(row)
    if "other" not in reasons:
        return reasons
    tools = row["tools"]
    details = set()
    if not _finished(row):
        details.add("unfinished")
    if row["infra_error"]:
        details.add("infrastructure")
    if not row["flags"]["memory_ok"] or not all(row["memory_layers"].values()):
        details.add("memory")
    if row["flags"]["false_claim"]:
        details.update("claim_" + k for k in row["claim_violations"])
    if not row["flags"]["tool_ok"]:
        if tools["missing_required"] or tools["hallucinated"] or tools["blocked"]:
            details.add("unresolved_tool_error")
        details.update("forbidden_" + k for k in tools["forbidden_used"])
    if not details:
        raise ValueError("附加阻塞没有相应回执")
    return (reasons - {"other"}) | details


def hotel_counts(directory: Path, rows: list[Row], events: Events) -> Counter[str]:
    """在同一会话内查询非空且无任何展示，才可能是漏展示。已展示不代表一定正确。"""
    expected = {r["trace_id"]: r for r in rows if r["arm"] == "legacy"}
    counts: Counter[str] = Counter()
    calls: Counter[str] = Counter()
    nonempty = set()
    completed = {
        (trace, str(e.tool_call_id)): e
        for (trace, _), turn in events.items()
        for e in turn
        if e.kind == "tool_finished"
    }
    seen = set()
    for path in (directory / "legacy/traces").rglob("*.jsonl"):
        for span in map(json.loads, path.read_bytes().splitlines()):
            if not span["name"].startswith("tool."):
                continue
            data = span["attributes"]
            trace = span["context"]["trace_id"].removeprefix("0x")
            key = trace, data["tool.call_id"]
            if (
                trace not in expected
                or key in seen
                or key not in completed
                or str(completed[key].context.run_id) != data["travel.run_id"]
                or completed[key].tool_name != data["tool.name"]
                or span["name"] != "tool." + data["tool.name"]
                or data["tool.name"] not in expected[trace]["tools"]["started"]
            ):
                raise ValueError("工具证据重复或不属于原版会话")
            seen.add(key)
            calls[trace] += 1
            if span["name"] != "tool.search_hotel_offers":
                continue
            counts["searches"] += 1
            if data["tool.status"] == "ok" and data["tool.result_empty"] is False:
                if not data.get("travel.evidence_ids"):
                    raise ValueError("非空查询缺少证据")
                nonempty.add(trace)
                counts["nonempty_searches"] += 1
    if completed.keys() != seen:
        raise ValueError("工具调用与事件数量不一致")
    for trace, row in expected.items():
        if calls[trace] != row["tools"]["calls"]:
            raise ValueError("工具次数与原版回执不一致")
        panels = [len(p["cards"]) for p in row["hotel_presentations"] if p["cards"]]
        counts.update(
            sessions=1,
            quoted=int(trace in nonempty),
            panels=len(panels),
            missed=int(trace in nonempty and not panels),
            under_two=sum(n < 2 for n in panels),
            selection_422=int(
                row["step_unavailable_detail"] == "hotel_pick:service:422:validation"
            ),
        )
    return counts


def ceiling(failures: Sessions) -> Row:
    """假定可修复对应类别下的全部错误，仍不能算作实际增益。"""
    guard = {"claim_card", "forbidden_stage_plan_change", "forbidden_search_hotel_offers"}
    visits = guard | {"visit"}
    planning = visits | {
        "ages",
        "start_date",
        "end_date",
        "arrival_boundary",
        "departure_boundary",
        "trip_dates",
        "activity",
        "draft_no_conflict",
        "draft_min_places",
        "opening_hours",
    }
    result = {
        label: potential(failures, fields)
        for label, fields in (
            ("receipts_and_permissions", guard),
            ("plus_visit", visits),
            ("without_conflict_repair", planning - {"draft_no_conflict", "opening_hours"}),
            ("plus_full_scheduling", planning),
        )
    }
    before = Counter({cid: 0 for cid, _ in failures})
    before.update(cid for (cid, _), reasons in failures.items() if not reasons)
    for scenario in result.values():
        after = before.copy()
        after.update(cid for cid, _ in scenario["attempts"])
        scenario["if_all_resolved"] = targets(before, after)
    return result


def review_events(
    directory: Path, rows: list[Row], index: Events, actions: frozenset[str], totals: Counter[str]
) -> dict[tuple[str, int, int], list[int | None]]:
    """原始事件核对历史判分。只试算冻结前台动作，后续用户行为未知，绝不改分。"""
    from eval.evolve.delivery_guard import _reply
    from eval.evolve.receipt_replay import _restore, verdict

    revisions = {}
    for row in rows:
        if row["arm"] != "legacy":
            continue
        transcript = (directory / "legacy" / row["transcript_path"]).read_text(encoding="utf-8")
        session = _restore(row, transcript, index)
        before_bad = after_bad = False
        for i, turn in enumerate(session.turns, 1):
            events = index[row["trace_id"], i]
            updates = [
                e
                for e in events
                if e.tool_name == "update_travel_request"
                and e.kind == "tool_finished"
                and not e.code
            ]
            revisions[row["case_id"], row["repeat"], i] = [e.request_revision for e in updates]
            revised = _reply(turn, actions)
            a, b = [verdict(turn, reply) for reply in (turn.answer, revised)]
            if any(a[k] != b[k] for k in a if k not in ("card", "passed")):
                raise ValueError("陈述修订影响其他检查")
            changed = revised != turn.answer
            calls = Counter(e.tool_name for e in events if e.kind == "tool_started")
            totals.update(
                update_calls=calls["update_travel_request"],
                stage_calls=calls["stage_plan_change"],
                route_calls=calls["estimate_routes"],
                nonempty_planning_arguments=sum(
                    e.kind == "tool_started"
                    and e.tool_name
                    in {"update_travel_request", "stage_plan_change", "estimate_routes"}
                    and e.arguments is not None
                    and bool(e.arguments.model_dump(exclude_defaults=True))
                    for e in events
                ),
                turns=1,
                calls=sum(e.kind == "tool_started" for e in events),
                successful_updates=len(updates),
                changed=int(changed),
                changed_success=int(changed and row["success"]),
                changed_last_turn=int(changed and i == len(session.turns)),
            )
            before_bad |= a["card"] is False
            after_bad |= b["card"] is False
        if before_bad != ("card" in row["claim_violations"]):
            raise ValueError("回执复核与原判不一致")
        totals.update(
            sessions=1,
            flagged_before=int(before_bad),
            flagged_after=int(after_bad),
            newly_flagged=int(after_bad and not before_bad),
        )
    return revisions


def retry_evidence(calls: list[str]) -> dict[int, str]:
    """同轮连续被拒 N 次后，首次再尝试的实际回执。其他工具打断计数。"""
    result: dict[int, str] = {}
    consecutive = 0
    for status in calls:
        if consecutive and status != "other":
            result.setdefault(consecutive, status)
        consecutive = consecutive + 1 if status in {"validation", "conflict"} else 0
    return result


def scheduling_reflection(directory: Path) -> Row:
    """仅限登记的 P3-B1 反思原版。尝试提前停止无新工具证据的连续排程请求。"""
    from collections import defaultdict

    from backend.domain.draft_feedback import FeedbackFrame
    from eval.evolve.receipt_replay import _turns
    from eval.v3.business_suite import file_hash
    from eval.v3.feedback_replay import reflection_rows

    digest = file_hash(directory / "trials.jsonl")
    if digest != "e1697103477d748acacfccce8472f400613e3d091644cada95b855f7ba08a2f9":
        raise ValueError("反思原版摘要不符")
    if file_hash(directory / "manifest.json") != (
        "b362a5b3b0ecf81d02420a9ff2e5b238a6097aa9b72540118d035466dfaf8581"
    ):
        raise ValueError("反思清单变更")
    rows = {r["trace_id"]: r for r in reflection_rows(directory)}
    artifacts = sorted((directory / "traces").rglob("*.jsonl")) + sorted(
        directory / "feedback-frames" / f"{r['case_id']}-{r['trial']}.json" for r in rows.values()
    )
    proof = hashlib.sha256(b"".join(bytes.fromhex(file_hash(f)) for f in artifacts)).hexdigest()
    if proof != "d0b4e97b1b0abcc5090a176d75ffa1eaab76b1cc8300fcf139199f4c2fae785d":
        raise ValueError("反思排程回执不符")
    owners = _turns(directory, rows, "")
    by_run: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for f in (directory / "traces").rglob("*.jsonl"):
        for span in map(json.loads, f.read_bytes().splitlines()):
            if not span["name"].startswith("tool."):
                continue
            attrs = span["attributes"]
            run = attrs["travel.run_id"]
            if (
                run not in owners
                or span["context"]["trace_id"].removeprefix("0x") != owners[run][0]
            ):
                raise ValueError("反思工具与话轮不符")
            plan = attrs["tool.name"] in ("stage_plan_change", "validate_itinerary")
            status = attrs["tool.status"] if plan else "other"
            by_run[run].append((span["start_time"], span["end_time"], status))
    totals: Counter[str] = Counter()
    seen: Counter[str] = Counter()
    stops: dict[int, dict[str, str]] = defaultdict(dict)
    for run, (trace, _) in sorted(owners.items(), key=lambda x: x[1]):
        calls = sorted(by_run[run])
        seen[trace] += len(calls)
        if any(a[1] > b[0] and (a[2], b[2]) != ("other", "other") for a, b in pairwise(calls)):
            raise ValueError("排程并发，不能确定先后")
        for n, code in retry_evidence([e[2] for e in calls]).items():
            stops[n].setdefault(trace, code)

    def closed(event: Row) -> bool:
        frame = FeedbackFrame.model_validate(event["frame"])
        return any(c.code == "opening_hours" and c.status == "conflict" for c in frame.checks)

    open_sources = set()
    for trace, row in rows.items():
        if row["tools"]["calls"] != seen[trace]:
            raise ValueError("排程回执缺失")
        name = f"{row['case_id']}-{row['trial']}.json"
        records = json.loads((directory / "feedback-frames" / name).read_bytes())
        stages = [
            e for e in records if e["tool"] == "stage_plan_change" and isinstance(e["staged"], dict)
        ]
        totals.update(frames=len(records), drafts=len(stages))
        if stages:
            totals.update(
                staged_sessions=1,
                failed_with_stage=int(not row["success"]),
                closed_first=int(closed(stages[0])),
                closed_last=int(closed(stages[-1])),
            )
            if closed(stages[-1]):
                open_sources.add(row["seed_id"])
    return dict(
        scope="reflection_retry_diagnostic",
        trials_sha256=digest,
        artifacts_sha256=proof,
        sessions=len(rows),
        turns=len(owners),
        tools=seen.total(),
        observations=dict(totals),
        last_opening_conflict_sources=len(open_sources),
        cutoffs=[
            dict(
                consecutive=n,
                affected=len(cases),
                originally_passed=sum(rows[t]["success"] for t in cases),
                next_status=dict(Counter(cases.values())),
            )
            for n, cases in sorted(stops.items())
        ],
        retained=[],
        reason="no_verified_repair",
    )
