"""三版复核。只读专用工作树、账本与真实模型回执，输出脱敏的配对统计。"""

import argparse
import json
import random
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.providers.claude_agent.budget import Budget
from backend.providers.claude_agent.live import phase2_checkout_root
from eval.core.report import distribution
from eval.v3.business_report import failed_checks, load_rows, paired, read_traces
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from eval.v3.triangle import ARMS
from scripts.live.historical_incident import verify_costs
from scripts.live.historical_report import field_failures, interactions, summarize
from scripts.live.triangle import BASE, RELIABILITY, Batch, add_batch, freeze, review

type Row = dict[str, Any]


def waits(rows: list[Row], arms: tuple[str, str], draws: int = 10000) -> Row:
    """按旅程整体重采，复用统一的向上取整分位数。每轮等待含工具与模型。"""
    groups: dict[str, dict[str, list[float]]] = {a: defaultdict(list) for a in arms}
    for row in rows:
        groups[row["arm"]][row["case_id"]].extend(t["latency_s"] for t in row["turns"])
    ids = sorted(groups[arms[0]])
    if (
        not ids
        or set(ids) != set(groups[arms[1]])
        or any(not values for a in arms for values in groups[a].values())
    ):
        raise ValueError("两组需有相同任务的等待记录")

    def diff(sample: list[str]) -> dict[str, float]:
        left, right = [distribution([s for key in sample for s in groups[a][key]]) for a in arms]
        return {k: float(str(right[k])) - float(str(left[k])) for k in ("p50", "p95")}

    rng = random.Random(37369)
    actual = diff(ids)
    values = [diff(rng.choices(ids, k=len(ids))) for _ in range(draws)]
    result: Row = {}
    for k, d in actual.items():
        seq = sorted(pair[k] for pair in values)
        result[k] = dict(
            seconds=d, low=seq[int(draws * 0.025)], high=seq[draws - 1 - int(draws * 0.025)]
        )
    return result


def events(path: Path, rows: list[Row], versions: dict[str, str]) -> Row:
    hits: Counter[str] = Counter()
    pending: list[Row] = []
    workers: set[str] = set()
    count = 0
    affected = []
    keys = {
        "visit_registration": "visits",
        "party_recovery": "party",
        "intake_recovery": "intake",
        "revision_relinked": "revision_link",
        "visit_prioritized": "visits",
        "visit_correction": "visits",
        "lookup_stopped": "lookup",
        "clause_recovery": "dispatch",
        "receipt_only": "dispatch",
        "party_clause": "dispatch",
        "followup_shown": "dispatch",
        "form_reminder": "dispatch",
    }
    with path.open(encoding="utf-8") as src:
        for line in src:
            if line.startswith("TRACE "):
                event = json.loads(line[6:])
                if event["ev"] == "worker_start":
                    workers.add(event["run"])
                if event["ev"] in keys:
                    pending.append(event)
            if not line.startswith("TRIAL "):
                continue
            r = rows[count]
            count += 1
            if line.split()[1:6] != [
                str(count),
                r["arm"],
                r["case_id"],
                str(r["repeat"]),
                r["status"],
            ]:
                raise ValueError("试次与执行事件顺序不符")
            if pending:
                affected.append(
                    dict(
                        case_id=r["case_id"],
                        repeat=r["repeat"],
                        success=r["success"],
                        attempts=len(pending),
                        **(
                            {"actions": dict(Counter(e["ev"] for e in pending))}
                            if "dispatch" in versions
                            or "intake" in versions
                            or "revision_link" in versions
                            else {}
                        ),
                    )
                )
            for e in pending:
                name = e["ev"]
                if (
                    r["arm"] != "on"
                    or e["run"] not in workers
                    or (name != "visit_prioritized" and e["policy"] != versions[keys[name]][:16])
                ):
                    raise ValueError("恢复串组或策略版本不一致")
                hits[name] += 1
                if e.get("written"):
                    hits[name + "_written"] += 1
            workers.clear()
            pending.clear()
    if len(rows) != count or pending or workers:
        raise ValueError("缺少试次或未归属事件")
    return dict(counts=dict(hits), trials=affected)


def compare_groups(rows: list[Row], reference: str) -> Row:
    labels = reference, "on"
    pair = [r for r in rows if r["arm"] in labels]
    return dict(
        rates=summarize(pair, "success", labels),
        without_tail_or_replay=summarize(pair, "first_pass", labels),
        gained_lost=paired(pair, labels)["delta"],
        wait_delta_95=waits(pair, labels),
        first_turn={
            a: distribution([r["turns"][0]["latency_s"] for r in pair if r["arm"] == a])
            for a in labels
        },
        success_turns={
            a: distribution(
                [t["latency_s"] for r in pair if r["arm"] == a and r["success"] for t in r["turns"]]
            )
            for a in labels
        },
    )


def three_way(rows: list[Row]) -> Row:
    combined: Row = {"arms": {}, "outcomes": {}}
    for reference in ARMS[:2]:
        labels = reference, "on"
        result = paired([r for r in rows if r["arm"] in labels], labels)
        combined["arms"].update(result["arms"])
        combined["interaction_version"] = result.get("interaction_version")
        for key, values in result["outcomes"].items():
            combined["outcomes"].setdefault(key, {}).update(values)
    return combined


def audit(directory: Path, budget: Budget, *, batch: Batch = BASE) -> Row:
    pilot = batch != BASE
    manifest = json.loads((directory / "manifest.json").read_bytes())
    start = manifest.pop("ledger")
    expected = freeze(batch=batch)
    expected["checkout"] = manifest["checkout"]
    rows = load_rows(directory)
    if expected != manifest or start[1] != batch.start:
        raise ValueError("登记与冻结版本不同")
    review(rows, start, batch=batch)
    cases = batch.cases()
    log = directory.parent / batch.output.name.replace("-paired", "-live.log")
    versions = manifest["versions"]["on"]
    result = three_way(rows)
    if result.get("interaction_version") != manifest["interaction_version"]:
        raise ValueError("交互口径不同")
    broad = {c.case_id for c in cases[:10]}
    proof = {
        k: manifest[k]
        for k in (
            "protocol",
            "revisions",
            "seed",
            "suite",
            "trees",
            "versions",
            "scoring_version",
            "model",
            "profile",
        )
    }
    output = dict(
        **result,
        **proof,
        ledger_requests=sum(r["requests"] for r in rows),
        ledger_cny=verify_costs(rows, start, budget),
        receipts=read_traces(directory, rows, manifest["revisions"]),
        manifest_sha256=file_hash(directory / "manifest.json"),
        trials_sha256=file_hash(directory / "trials.jsonl"),
        historical=compare_groups(rows, "legacy"),
        incremental=compare_groups(rows, "off"),
        segments={}
        if pilot
        else {
            name: three_way([x for x in rows if (x["case_id"] in broad) == flag])["arms"]
            for name, flag in (("broad", True), ("enriched", False))
        },
        stages=events(log, rows, versions),
        edits=interactions(rows, log, versions["edit_recovery"], target="on"),
        fields=field_failures(
            cases,
            [
                dict(arm=r["arm"], case_id=r["case_id"], failed_checks=failed_checks(r))
                for r in rows
            ],
            ARMS,
        ),
        trials=[
            dict(
                {
                    k: r[k]
                    for k in (
                        "case_id",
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
                turn_s=[t["latency_s"] for t in r["turns"]],
                failed_checks=sorted(failed_checks(r)),
            )
            for r in rows
        ],
    )

    if pilot:
        from eval.v3.harness_audit import assessment

        output["split"] = manifest["split"]
        output["assessment"] = assessment(
            rows, cases, output, expected_size=18 if batch == RELIABILITY else 12
        )
        if batch == RELIABILITY:
            incomplete = {
                a: sum(
                    t["status"] != "completed" or not t.get("answer", "").strip()
                    for r in rows
                    if r["arm"] == a
                    for t in r["turns"]
                )
                for a in ARMS
            }
            output["noncompleted_or_blank_turns"] = incomplete
            if incomplete["on"] > 0:
                output["assessment"]["eligible_for_confirmation"] = False
        if "dispatch" in versions:
            # 敏感性分析按整个旅程排除，所有组同步。它不改变预注册分母和验收。
            stages = output["stages"]
            excluded = {t["case_id"] for t in stages["trials"] if t["actions"].get("receipt_only")}
            other = [r for r in rows if r["case_id"] not in excluded]
            output["receipt_sensitivity"] = dict(
                excluded_journeys=sorted(excluded),
                remaining=len(cases) - len(excluded),
                arms=three_way(other)["arms"] if other else {},
            )
            if not stages["trials"]:
                output["assessment"]["eligible_for_confirmation"] = False
        offset = start[0]
        entries = budget.entries()
        ids = [e.request_id for e in entries if e.kind == "attempt"]
        request_ids = set(ids[offset : offset + output["ledger_requests"]])
        if request_ids - {e.request_id for e in entries if e.kind == "settled"}:
            raise ValueError("本批请求仍有预占未结算")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_batch(parser)
    batch = parser.parse_args().batch
    root = phase2_checkout_root(ROOT) / ".cache"
    budget = Budget(
        root / "model-budget/phase2-deepseek.jsonl",
        root / "m02-protocol/ledger.jsonl",
        Decimal(0),
        phase2=True,
    )
    print(
        json.dumps(
            audit(batch.output, budget, batch=batch),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
