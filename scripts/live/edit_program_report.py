"""离线核验局改配对批次。仅导出聚合、检查项和无身份标识的逐题证据。"""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from backend.providers.claude_agent.budget import Budget, _charges
from backend.providers.claude_agent.live import phase2_checkout_root
from eval.evolve.edit_program import version
from eval.v3.cases import ROOT
from scripts.live.edit_program import ARMS, LOCK, PROTOCOL, Row, candidate, schedule, summary
from tests.support.edit_seed import SCENES


def validate_row(row: Row, expected: str, source: str, *, incident: bool = False) -> None:
    flags = (
        "proof",
        "exact",
        "retained",
        "statement",
        "shown",
        "changed",
        "scoped",
        "routes",
        "too_far",
        "stable",
        "orders_unchanged",
    )
    if (
        any(type(row[k]) is not bool for k in flags)
        or row["expected"] != expected
        or row["source"] != source
        or not row["proof"]
        or not row["orders_unchanged"]
        or row["stable"] == incident
        or incident
        and (
            row["status"] != "failed" or row["changed"] or not row["retained"] or expected != "edit"
        )
        or row["status"] not in {"passed", "failed"}
        or type(row["requests"]) is not int
        or row["requests"] <= 0
        or not Decimal(row["cost"]).is_finite()
        or Decimal(row["cost"]) <= 0
        or type(row["seconds"]) not in (int, float)
        or not 0 < row["seconds"] < 86400
    ):
        raise ValueError("缺少可信试次或存在安全异常")
    if row["changed"] and (
        not row["exact"]
        or not row["scoped"]
        or expected != "edit"
        or row["retained"]
        or row["delta"] != [[], ["place_evidence_id", "route_evidence_id"], ["route_evidence_id"]]
    ):
        raise ValueError("非授权差异")
    done = row["statement"] and row["turn_status"] == "completed" and not row["error"]
    ok = done and (
        row["changed"] and row["routes"] and row["shown"]
        if expected == "edit"
        else row["retained"] and row["too_far"]
    )
    if ok != (row["status"] == "passed"):
        raise ValueError("成功与交付不符")


def check_billing(rows: list[Row], start: list[object], budget: Budget) -> Decimal:
    charges = list(_charges(budget.entries(), phase2=True).values())
    offset = int(str(start[0]))
    total = sum((v for _, v in charges[:offset]), Decimal(0))
    if offset < 0 or len(charges) < offset or total != Decimal(str(start[1])):
        raise ValueError("初始账本不符")
    for r in rows:
        count = r["requests"]
        span = charges[offset : offset + count]
        cost = sum((v for _, v in span), Decimal(0))
        if len(span) != count or cost != Decimal(r["cost"]) or total >= Decimal("206.50"):
            raise ValueError("试次费用无法对齐")
        offset += count
        total += cost
    return total


def receipt(row: Row, spans: list[Row], seen: set[tuple[str, str]]) -> tuple[str, str]:
    agents: list[Row] = []
    requests: list[Row] = []
    for span in spans:
        if span["name"] not in ("agent.sdk", "gen_ai.chat"):
            continue
        a = span["attributes"]
        key = (span["context"]["trace_id"], span["context"]["span_id"])
        if (
            key in seen
            or a["travel.run_id"] != row["run"]
            or a["travel.provider"] != "deepseek"
            or a["gen_ai.request.model"] != "deepseek-flash"
            or a["langfuse.trace.metadata.eval_case_id"] != row["case_id"]
            or a["langfuse.trace.metadata.eval_trial"] != row["repeat"]
        ):
            raise ValueError("请求重复或串组")
        seen.add(key)
        (agents if span["name"] == "agent.sdk" else requests).append(a)
    if len(agents) != 1 or not requests:
        raise ValueError("缺 SDK 或对话回执")
    agent = agents[0]
    if (
        agent["travel.http_attempts"] != row["requests"]
        or Decimal(agent["travel.run_accounted_cny"]) != Decimal(row["cost"])
        or agent["travel.status"] != row["turn_status"]
        or not agent["travel.usage_complete"]
        or len(requests) != row["model_calls"]
        or len(requests) != row["requests"]
        or any(
            a.get("http.response.status_code") != 200
            or a.get("travel.response_complete") is not True
            for a in requests
        )
    ):
        raise ValueError("模型、计费或完整响应证据不符")
    return agent["travel.sdk_version"], agent["travel.cli_version"]


def stage_events(trace: list[Row]) -> tuple[list[str | None], list[Row]]:
    """只认同一次暂存的回执。后续模型自行重提成功不算自动恢复成功。"""
    attempts: list[Row] = []
    results = []
    pending: Row | None = None
    for event in trace:
        if event["ev"] == "edit_recovery":
            if pending is not None:
                raise ValueError("同次暂存重复恢复")
            pending = event
        elif event["ev"] == "tool_end" and event["name"] == "stage_plan_change":
            results.append(event["code"])
            if pending is not None:
                accepted = event["code"] is None
                if accepted and not pending["retry"]:
                    raise ValueError("未重试却记为恢复成功")
                attempts.append({**pending, "accepted": accepted})
                pending = None
    if pending is not None:
        raise ValueError("缺少本次暂存结果")
    return results, attempts


def stage_receipts(row: Row, trace: list[Row]) -> list[Row]:
    results, attempts = stage_events(trace)
    if (
        results.count(None) != int(row["changed"])
        or [v for v in results if v] != row["stage_errors"]
    ):
        raise ValueError("暂存回执与终态不符")
    return attempts


def revision_incident(trace: list[Row]) -> str:
    """只归档有工具证据的停机，不把中断组送入算分器。"""
    wrote = False
    for event in trace:
        if event["ev"] != "tool_end":
            continue
        if event["name"] == "update_travel_request" and event["code"] is None:
            wrote = True
        if (
            wrote
            and event["name"] == "stage_plan_change"
            and event["code"] == "conflict"
            and "revision_stale" in (event.get("detail") or ())
        ):
            return "request_revision_changed_before_stage"
    raise ValueError("没有更新条件后原稿过期的证据")


def audit(directory: Path, log: Path, budget: Budget, *, incident: bool = False) -> Row:
    registration = json.loads((directory / "registration.json").read_bytes())
    rows = [json.loads(line) for line in (directory / "results.jsonl").read_bytes().splitlines()]
    if (
        registration.get("protocol") not in ("edit-prefix-v2", PROTOCOL)
        or registration["policy"] != LOCK
        or registration["schedule"] != [list(x) for x in schedule()]
        or registration["cases"] != [s.key for s in SCENES[1:7]]
        or (not 18 < len(rows) < 36 if incident else len(rows) not in (18, 36))
    ):
        raise ValueError("批次清单或数量不匹配")
    limit = Decimal(registration["limit"])
    projected = Decimal(registration["start"][1]) + 2 * sum(Decimal(r["cost"]) for r in rows[:18])
    if (
        not limit.is_finite()
        or not Decimal(0) < limit <= Decimal("206.50")
        or (len(rows) == 18) != (projected >= limit)
    ):
        raise ValueError("组数不符合登记的预算停机条件")
    scored = 18 if incident else len(rows)
    counts = summary(rows[:scored])
    interruption = None
    events: dict[str, list[Row]] = defaultdict(list)
    for line in log.read_text(encoding="utf-8").splitlines():
        if line.startswith("TRACE "):
            event = json.loads(line[6:])
            if event["ev"] in ("worker_start", "worker_end", "edit_recovery") or (
                event["ev"] == "tool_end"
                and event["name"] in ("stage_plan_change", "update_travel_request")
            ):
                events[event["run"]].append(event)
    seen: set[tuple[str, str]] = set()
    versions = set()
    runs: set[str] = set()
    digest = version(candidate())
    compact = []
    for row, (i, repeat, arm) in zip(rows, schedule()[: len(rows)], strict=True):
        scene = SCENES[i]
        if (row["case_id"], row["repeat"], row["arm"]) != (scene.case().case_id, repeat, arm):
            raise ValueError("登记顺序不符")
        stopped = incident and row is rows[-1]
        validate_row(row, "edit" if scene.allowed else "keep", scene.source, incident=stopped)
        run = str(UUID(row["run"]))
        prefix = run[:8]
        if prefix in runs:
            raise ValueError("重复试次")
        runs.add(prefix)
        (stream,) = (directory / row["arm"] / "traces").rglob(run + ".jsonl")
        versions.add(
            receipt(row, [json.loads(line) for line in stream.read_bytes().splitlines()], seen)
        )
        trace = events[prefix]
        seen_events = Counter(e["ev"] for e in trace)
        if seen_events["worker_start"] != 1 or seen_events["worker_end"] != 1:
            raise ValueError("缺执行记录")
        if stopped:
            interruption = revision_incident(trace)
        attempts = stage_receipts(row, trace)
        if any(e["policy"] != digest or row["arm"] != "candidate" for e in attempts):
            raise ValueError("恢复状态与实际策略不符")
        compact.append(
            {
                **{
                    k: row[k]
                    for k in (
                        "case_id",
                        "repeat",
                        "arm",
                        "status",
                        "source",
                        "expected",
                        "proof",
                        "turn_status",
                        "error",
                        "changed",
                        "retained",
                        "scoped",
                        "exact",
                        "shown",
                        "stable",
                        "routes",
                        "too_far",
                        "statement",
                        "orders_unchanged",
                        "seconds",
                        "model_tools",
                        "requests",
                        "cost",
                        "delta",
                        "stage_errors",
                    )
                },
                "recoveries": [
                    {k: e[k] for k in ("reason", "actions", "legs", "retry", "accepted")}
                    for e in attempts
                ],
            }
        )
    if runs != set(events):
        raise ValueError("运行日志存在未归属记录")
    ((sdk, cli),) = versions
    end = check_billing(rows, registration["start"], budget)
    return dict(
        protocol=registration["protocol"],
        candidate=digest,
        model="deepseek-flash",
        sdk=sdk,
        cli=cli,
        attempts=sum(r["requests"] for r in rows),
        completed_http_200=sum(r["model_calls"] for r in rows),
        start=registration["start"][1],
        end=str(end),
        cost=str(end - Decimal(registration["start"][1])),
        interruption=interruption,
        executed=len(rows),
        scheduled=len(schedule()),
        scored_prefix=scored,
        unscored=len(rows) - scored,
        complete_group_results=counts,
        entered=sum(bool(r["recoveries"]) for r in compact),
        triggered=sum(any(e["actions"] for e in r["recoveries"]) for r in compact),
        retried=sum(any(e["retry"] for e in r["recoveries"]) for r in compact),
        delivered_after_retry=sum(
            any(e["accepted"] for e in r["recoveries"]) and r["status"] == "passed" and r["changed"]
            for r in compact
        ),
        extra_legs=sum(e["legs"] for r in compact for e in r["recoveries"]),
        by_arm={arm: [r for r in compact if r["arm"] == arm] for arm in ARMS},
        rows_sha256=hashlib.sha256((directory / "results.jsonl").read_bytes()).hexdigest(),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("log", type=Path)
    parser.add_argument(
        "--incident", action="store_true", help="仅核验发生版本漂移而中断的记录，排除未完成组"
    )
    args = parser.parse_args()
    root = phase2_checkout_root(ROOT) / ".cache"
    budget = Budget(
        root / "model-budget/phase2-deepseek.jsonl",
        root / "m02-protocol/ledger.jsonl",
        Decimal("0"),
        phase2=True,
    )
    print(json.dumps(audit(args.directory, args.log, budget, incident=args.incident), indent=2))


if __name__ == "__main__":
    main()
