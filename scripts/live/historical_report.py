"""只在 36 个旅程的全部 216 次完成后发布历史对照成绩。"""

import argparse
import json
from collections import defaultdict
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.providers.claude_agent.budget import Budget
from backend.providers.claude_agent.live import phase2_checkout_root
from eval.core.paired import Trial, compare
from eval.v3.business_report import delivery_gaps, failed_checks, load_rows, paired, read_traces
from eval.v3.business_suite import COUNTS, file_hash
from eval.v3.cases import ROOT, RequestFieldCheck, V3Case
from eval.v3.historical import ARMS, BRIDGE, REVISIONS, draw
from eval.v3.score import SCORING_VERSION
from scripts.live.edit_program_report import stage_events
from scripts.live.historical_incident import ERROR, INDEX, PATCHED, review_history, verify_costs
from scripts.live.historical_pair import OUTPUT, compare_registration, freeze

type Row = dict[str, Any]


def summarize(rows: list[Row], field: str, labels: tuple[str, str] = ARMS) -> Row:
    # 同一任务的三次重复不可当成三个独立用户。按旅程聚类。
    bits: dict[str, dict[str, list[int]]] = {k: {} for k in labels}
    for row in rows:
        bits[row["arm"]].setdefault(row["case_id"], []).append(int(row[field]))
    result: Row = {}
    for key, minimum in (("pass_at_3", 1), ("pass_power_3", 3), ("single", None)):
        trials: dict[str, list[Trial]] = {}
        for arm in labels:
            records: list[Trial] = []
            for cid, sequence in bits[arm].items():
                if len(sequence) != 3:
                    raise ValueError("同一旅程必须重复三次")
                values = sequence if minimum is None else [int(sum(sequence) >= minimum)]
                records.extend(Trial(cid, i, bool(v), v, cid) for i, v in enumerate(values, 1))
            trials[arm] = records
        diff = compare(trials[labels[0]], trials[labels[1]], draws=10000)
        result[key] = dict(
            counts={k: sum(t.passed for t in ts) for k, ts in trials.items()},
            denominator=diff.trials,
            paired_delta_95=asdict(diff.pass_rate),
            exact_p=diff.mcnemar_p if minimum is not None else None,
        )
    return result


def clean_pairs(rows: list[Row]) -> list[Row]:
    # 任一方缺判分，双方整道题都不能进入完整配对分析。
    incomplete = {r["case_id"] for r in rows if r["success"] is None}
    return [r for r in rows if r["case_id"] not in incomplete]


def bounds(rows: list[Row], field: str) -> Row:
    """全样本可识别的通过数上下界，不填补原始结果。"""
    result: Row = {}
    for arm in ARMS:
        cases: dict[str, list[bool | None]] = defaultdict(list)
        for row in rows:
            if row["arm"] == arm:
                cases[row["case_id"]].append(row[field])
        if any(len(seq) != 3 for seq in cases.values()):
            raise ValueError("上下界要求全部已执行")
        result[arm] = {
            name: [
                sum(reduce([u if v is None else v for v in seq]) for seq in cases.values())
                for u in (False, True)
            ]
            for name, reduce in (("pass_at_3", any), ("pass_power_3", all), ("single", sum))
        }
    return result


def interactions(rows: list[Row], log: Path, policy: str, *, target: str = ARMS[1]) -> Row:
    """按串行试次和轮次分别核对局改动作，不把下一轮补救记到本次重试。"""
    seen = 0
    workers: set[str] = set()
    stages: dict[str, list[Row]] = defaultdict(list)
    totals = dict(
        stage_calls=0,
        events=0,
        retries=0,
        accepted=0,
        triggered_trials=0,
        passed_after_event=0,
        passed_with_accepted_retry=0,
    )
    with log.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("TRACE "):
                event = json.loads(line[6:])
                if event["ev"] == "worker_start":
                    workers.add(event["run"])
                if event["ev"] == "edit_recovery" or (
                    event["ev"] == "tool_end" and event["name"] == "stage_plan_change"
                ):
                    stages[event["run"]].append(event)
            if line.strip() == f"AttributeError: {ERROR}":
                if (
                    seen != INDEX
                    or seen >= len(rows)
                    or rows[seen]["status"] != "error"
                    or not workers
                    or any(e["ev"] == "edit_recovery" for events in stages.values() for e in events)
                ):
                    raise ValueError("未登记的评分中断")
                seen += 1
                workers.clear()
                stages.clear()
                continue
            if not line.startswith("TRIAL "):
                continue
            if seen >= len(rows):
                raise ValueError("批次外的试次")
            row = rows[seen]
            seen += 1
            if (
                line.split()[1:6]
                != [str(seen), row["arm"], row["case_id"], str(row["repeat"]), row["status"]]
                or not workers
                or not stages.keys() <= workers
            ):
                raise ValueError("缺少或错配执行日志")
            extra = any(
                tag.startswith(("tail:", "replay:"))
                for turn in row["conditional_reply_predicates"]
                for tag in turn
            )
            if row["first_pass"] is not (row["success"] and not extra):
                raise ValueError("额外收尾或重放记录不符")
            hit = accepted = False
            for trace in stages.values():
                calls, attempts = stage_events(trace)
                if row["arm"] == target:
                    totals["stage_calls"] += len(calls)
                for event in attempts:
                    if row["arm"] != target or event["policy"] != policy[:16]:
                        raise ValueError("恢复策略串组或版本不符")
                    hit = True
                    totals["events"] += 1
                    totals["retries"] += int(event["retry"])
                    totals["accepted"] += int(event["accepted"])
                    accepted |= bool(event["accepted"])
            totals["triggered_trials"] += int(hit)
            totals["passed_after_event"] += int(hit and row["success"])
            totals["passed_with_accepted_retry"] += int(accepted and row["success"])
            stages.clear()
            workers.clear()
    if seen != len(rows) or stages or workers:
        raise ValueError("执行日志不完整")
    return totals


def field_failures(cases: list[V3Case], rows: list[Row], labels: tuple[str, ...] = ARMS) -> Row:
    # 同一字段可对应不同检查名。按题面绑定的实际字段归并，每试次每字段只算一次。
    fields = {
        c.case_id: {q.id: q.field for q in c.hard_checks if isinstance(q, RequestFieldCheck)}
        for c in cases
    }
    result: Row = {}
    for arm in labels:
        affected: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            if row["arm"] == arm:
                cid = row["case_id"]
                for field in {fields[cid][k] for k in row["failed_checks"] if k in fields[cid]}:
                    affected[field].append(cid)
        result[arm] = {
            field: dict(tasks=len(set(ids)), trials=len(ids))
            for field, ids in sorted(affected.items())
        }
    return result


def audit(directory: Path, budget: Budget) -> Row:
    manifest = json.loads((directory / "manifest.json").read_bytes())
    start = manifest.pop("ledger")
    executed = load_rows(directory)
    incident = review_history(directory, executed, start)
    expected = freeze()
    if incident:
        # receipt 已验证清单原始散列。离线核验可搬迁，续跑仍要求原账本目录。
        expected["checkout"] = manifest["checkout"]
    compare_registration(manifest, expected, incident)
    cases = draw()
    rows = clean_pairs(executed)
    results = paired(rows, ARMS)
    if results.get("interaction_version") != manifest["interaction_version"] or any(
        type(r["first_pass"]) is not bool for r in rows
    ):
        raise ValueError("交互协议或首次交付标记错误")
    return dict(
        **results,
        executed=len(executed),
        paired_trials=len(rows),
        scope=dict(ledger_provider_recovery="all executed", arms_final_latency="complete pairs"),
        scored=sum(r["success"] is not None for r in executed),
        full_sample_count_bounds=bounds(executed, "success"),
        full_sample_without_tail_or_replay_bounds=bounds(executed, "first_pass"),
        excluded_from_paired=sorted({r["case_id"] for r in executed if r["success"] is None}),
        legacy_scoring_patch_after_trial=INDEX + 1 if incident else None,
        patched_legacy_digest=PATCHED,
        model=manifest["model"],
        revisions=REVISIONS,
        bridge=BRIDGE,
        suite_sha256=manifest["suite"],
        profile=manifest["profile"],
        current_edit_recovery=interactions(
            executed,
            directory.parent / "p335-live.log",
            manifest["versions"][ARMS[1]]["edit_recovery"],
        ),
        trees=manifest["trees"],
        versions=manifest["versions"],
        scoring_version=SCORING_VERSION,
        suite="business305-history36",
        seed=manifest["seed"],
        manifest_sha256=file_hash(directory / "manifest.json"),
        trials_sha256=file_hash(directory / "trials.jsonl"),
        ledger_requests=sum(r["requests"] for r in executed),
        ledger_cny=verify_costs(executed, start, budget),
        provider=read_traces(directory, executed, REVISIONS),
        final=summarize(rows, "success"),
        without_tail_or_replay=summarize(rows, "first_pass"),
        delivery_gaps=delivery_gaps(cases, rows, ARMS),
        request_field_failures=field_failures(
            cases,
            [
                dict(arm=r["arm"], case_id=r["case_id"], failed_checks=failed_checks(r))
                for r in rows
            ],
        ),
        by_group={
            g: paired([r for r in rows if r["case_id"].startswith(f"biz-{g}-")], ARMS)["delta"]
            for g in COUNTS
        },
        # 用于复算，无用户话语、工具正文、账号与跟踪 ID。
        trials=[
            dict(
                {
                    k: r.get(k)
                    for k in (
                        "case_id",
                        "status",
                        "infra_error",
                        "arm",
                        "repeat",
                        "success",
                        "first_pass",
                        "cost_cny",
                        "requests",
                        "total_s",
                        "card_clicks",
                        "form_submissions",
                    )
                },
                turn_s=[t["latency_s"] for t in r["turns"]] if "turns" in r else None,
                failed_checks=sorted(failed_checks(r)) if "checks" in r else None,
            )
            for r in executed
        ],
    )


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    root = phase2_checkout_root(ROOT) / ".cache"
    budget = Budget(
        root / "model-budget/phase2-deepseek.jsonl",
        root / "m02-protocol/ledger.jsonl",
        Decimal(0),
        phase2=True,
    )
    print(json.dumps(audit(OUTPUT, budget), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
