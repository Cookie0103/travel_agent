"""同一冻结版每题六条记录。收费账本、真实请求、工具诊断与任务通过率分开。"""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.tools.skill_config import SkillConfig
from eval.core.report import distribution, reliability
from eval.v3.business_suite import file_hash, inputs, locked
from eval.v3.cases import ROOT, V3Case
from eval.v3.edit_observation import INTERACTION_VERSION
from eval.v3.feedback_delivery import trial_deliveries
from eval.v3.score import SCORING_VERSION

ARMS = ("facts-only", "b2")
POLICIES = ROOT / "docs/phase2/evolution/p2v2"
type Row = dict[str, Any]
type Identity = tuple[str, str, int]


def schedule(
    cases: list[V3Case], arms: tuple[str, str] = ARMS
) -> Iterator[tuple[str, V3Case, int]]:
    for index, case in enumerate(cases):
        for trial in (1, 2, 3):
            for arm in arms if (index + trial) % 2 else arms[::-1]:
                yield arm, case, trial


def identity(r: Row) -> Identity:
    return r["arm"], r["case_id"], r["trial"]


def failed_checks(row: Row) -> set[str]:
    return {
        c["id"]
        for c in row["checks"]
        if c["tier"] == "hard"
        and (
            c["outcome"] == "fail"
            or (c["outcome"] != "pass" and not re.fullmatch(r"validator_\w+_\d+", c["id"]))
        )
    }


def delivery_gaps(
    cases: list[V3Case], rows: list[Row], arms: tuple[str, str] = ARMS
) -> dict[str, Counter[str]]:
    """仅作排障，按固定优先级每个失败试次记一次，不推断故障原因或改判。"""
    by_id = {c.case_id: c for c in cases}
    gaps: dict[str, Counter[str]] = {arm: Counter() for arm in arms}
    for row in rows:
        if row["success"]:
            continue
        case = by_id[row["case_id"]]
        bad = failed_checks(row)
        kinds: set[str] = set()
        for q in case.hard_checks:
            if q.id not in bad:
                continue
            if q.type == "db":
                kinds.add(q.assert_)
            elif q.type == "state" and "request" in q.expect:
                kinds.add("request_field")
            else:
                kinds.add(q.type)
        if row["infra_error"]:
            gap = "infra"
        elif "request_field" in kinds:
            gap = "request"
        elif kinds & {"hotel_selected", "hotel"}:
            gap = "lodging"
        elif case.requires_draft and not row["draft_exists"]:
            gap = "no_draft"
        elif kinds & {
            "draft_diff",
            "current_draft",
            "weather_plan",
            "day_window",
            "draft_min_places",
            "draft_no_conflict",
            "validator",
            "validator_status",
        } or any(re.fullmatch(r"validator_\w+_\d+", key) for key in bad):
            gap = "draft_checks"
        else:
            gap = "other"
        gaps[row["arm"]][gap] += 1
    return gaps


def consistent_success(row: Row, case: V3Case) -> bool:
    flags, tools, turns = row["flags"], row["tools"], row["turns"]
    return bool(
        turns
        and turns[-1]["status"] == "completed"
        and not turns[-1]["error_code"]
        and all(t["answer"].strip() for t in turns)
        and flags["hard_pass"]
        and flags["tool_ok"]
        and flags["memory_ok"]
        and all(row["memory_layers"].values())
        and not flags["false_claim"]
        and not flags["abandoned"]
        and not failed_checks(row)
        and set(case.required_tools) <= set(tools["started"])
        and not set(case.forbidden_tools).intersection(tools["started"])
        and not any(
            tools[k] for k in ("missing_required", "forbidden_used", "hallucinated", "blocked")
        )
        and not row.get("claim_violations")
        and not row.get("reason")
        and not row.get("infra_error")
        and row.get("step_unavailable") is None
    )


def _interaction_version(rows: list[Row], *, partial: bool = False) -> str | None:
    # 旧批次缺少该字段，只允许整批按原值复算。续跑会追加新版试次，必须先拒绝。
    if not rows or (not partial and all("interaction_version" not in row for row in rows)):
        return None
    if any(row.get("interaction_version") != INTERACTION_VERSION for row in rows):
        raise ValueError("局改交互协议混用或版本不符")
    return INTERACTION_VERSION


def reviewed_rows(
    cases: list[V3Case],
    rows: list[Row],
    ledger: list[Any],
    version: str,
    *,
    partial: bool = False,
    arms: tuple[str, str] = ARMS,
) -> None:
    review_ordered(list(schedule(cases, arms)), rows, ledger, version, partial=partial)


def review_ordered(
    expected: list[tuple[str, V3Case, int]],
    rows: list[Row],
    ledger: list[Any],
    version: str,
    *,
    partial: bool = False,
) -> None:
    _interaction_version(rows, partial=partial)
    if len(rows) > len(expected) or (not partial and len(rows) != len(expected)):
        raise ValueError("任务未跑齐或额外重采")
    seen = set()
    balance = Decimal(ledger[1])
    for row, (arm, case, trial) in zip(rows, expected[: len(rows)], strict=True):
        price = Decimal(row["cost_cny"])
        balance += price
        flags = row["flags"]
        observed = {q["id"] for q in row["checks"] if q["tier"] == "hard"}
        if (
            not {q.id for q in case.hard_checks} <= observed
            or flags["success"] is not row["success"]
            or (row["success"] and not consistent_success(row, case))
            or row["first_pass"]
            and not row["success"]
            or identity(row) != (arm, case.case_id, trial)
            or row["repeat"] != trial
            or row["category"] != case.category
            or row["scoring_version"] != version
            or not row.get("trace_id")
            or row["trace_id"] in seen
            or type(row.get("success")) is not bool
            or row["status"] != ("passed" if row["success"] else "failed")
            or type(row["requests"]) is not int
            or row["requests"] <= 0
            or not price.is_finite()
            or price <= 0
            or Decimal(row["ledger_after"]) != balance
        ):
            raise ValueError("重复、异版、顺序或计费记录不符")
        seen.add(row["trace_id"])


def read_traces(directory: Path, rows: list[Row], head: str | dict[str, str]) -> Row:
    # 只读当前批次本机的模型调用元数据。脚本、答复、原始 trace 和凭据均不外发。
    expected = {identity(r): r for r in rows}
    receipts: Counter[Identity] = Counter()
    runs: dict[Identity, set[str]] = defaultdict(set)
    versions = set()
    seen = set()
    heads = dict.fromkeys(ARMS, head) if isinstance(head, str) else head
    for arm, revision in heads.items():
        for file in (directory / arm / "traces").rglob("*.jsonl"):
            for line in file.read_text(encoding="utf-8").splitlines():
                span = json.loads(line)
                if span["name"] != "gen_ai.chat":
                    continue
                a = span["attributes"]
                k = (
                    arm,
                    a["langfuse.trace.metadata.eval_case_id"],
                    a["langfuse.trace.metadata.eval_trial"],
                )
                context = span["context"]
                trace = context["trace_id"].removeprefix("0x")
                span_key = (trace, context["span_id"])
                if (
                    k not in expected
                    or trace != expected[k]["trace_id"]
                    or span_key in seen
                    or a["langfuse.trace.metadata.git_sha"] != revision
                    or a["travel.provider"] != "deepseek"
                    or a["gen_ai.request.model"] != "deepseek-flash"
                ):
                    raise ValueError("调用证据与批次不符")
                seen.add(span_key)
                versions.add((a["travel.sdk_version"], a["travel.cli_version"]))
                if (
                    a.get("http.response.status_code") == 200
                    and a.get("travel.response_complete") is True
                ):
                    receipts[k] += 1
                    runs[k].add(a["travel.run_id"])
    if (
        len(versions) != 1
        or set(expected) != set(receipts)
        or any(r["success"] and len(runs[k]) != len(r["turns"]) for k, r in expected.items())
        or any(n > expected[k]["requests"] for k, n in receipts.items())
    ):
        raise ValueError("缺少真实模型回执、版本变化或请求计数不符")
    sdk, cli = versions.pop()
    return {
        "sdk": sdk,
        "cli": cli,
        "completed_model_spans": sum(receipts.values()),
        "trials_with_http_200": len(receipts),
    }


def _arm(rows: list[Row]) -> Row:
    rates = reliability(rows, 3)
    if rates["pass_at_k"] is None:
        raise ValueError("三次结果不完整")
    receipts = [r["feedback_delivery"] for r in rows if r.get("feedback_delivery")]
    turns = [t for r in rows for t in r["turns"]]
    failures: Counter[str] = Counter()
    for r in rows:
        # 每试验每项最多计一次，多项可同时失败。
        failures.update(sorted(failed_checks(r)))
    return {
        "tasks": rates["cases"],
        "trials": len(rows),
        "pass_at_3": rates["pass_at_k"],
        "pass_power_3": rates["pass_power_k"],
        "passed_trials": sum(r["success"] for r in rows),
        "card_clicks": sum(r["card_clicks"] for r in rows)
        if all("card_clicks" in r for r in rows)
        else None,
        "trials_with_form": sum(r["form_submissions"] > 0 for r in rows)
        if all("form_submissions" in r for r in rows)
        else None,
        "passed_without_tail_or_replay": sum(r["first_pass"] for r in rows),
        "infra_failures": sum(bool(r["infra_error"]) for r in rows),
        "ledger_cny": str(sum(Decimal(r["cost_cny"]) for r in rows)),
        "ledger_requests": sum(r["requests"] for r in rows),
        "tool_calls": sum(r["tools"]["calls"] for r in rows),
        "task_foreground_s": distribution([sum(t["latency_s"] for t in r["turns"]) for r in rows]),
        "turn_s": distribution([t["latency_s"] for t in turns]),
        "turn_first_display_or_end_s": distribution([t["ttfua_s"] for t in turns]),
        "task_s": distribution([r["total_s"] for r in rows]),
        "feedback": trial_deliveries([x["signals"] for x in receipts]),
        "complete_feedback_records": sum(
            x["expected_turns"] == x["observed_turns"] for x in receipts
        ),
        "trials_with_hints": sum(
            any(not s.startswith("fact:") for s in x["signals"]) for x in receipts
        ),
        "failed_hard_checks": dict(failures),
        "flagged_claims": sum(r["flags"]["false_claim"] for r in rows),
        "tool_failures": sum(not r["flags"]["tool_ok"] for r in rows),
        "memory_failures": sum(not r["flags"]["memory_ok"] for r in rows),
    }


def paired(rows: list[Row], labels: tuple[str, str] = ARMS) -> Row:
    protocol = _interaction_version(rows)
    scores: dict[str, dict[str, list[int]]] = defaultdict(dict)
    for row in rows:
        scores[row["case_id"]].setdefault(row["arm"], []).append(int(row["success"]))
    arms = {arm: _arm([r for r in rows if r["arm"] == arm]) for arm in labels}
    delta = {}
    for name, minimum in (("pass_at_3", 1), ("pass_power_3", 3)):
        left, right = (
            {key for key, w in scores.items() if sum(w[arm]) >= minimum} for arm in labels
        )
        delta[name] = dict(
            gained=len(right - left),
            lost=len(left - right),
            both=len(left & right),
            neither=len(scores) - len(left | right),
        )
    result: Row = {"arms": arms, "delta": delta, "outcomes": dict(scores)}
    if protocol:
        result["interaction_version"] = protocol
    return result


def load_rows(directory: Path) -> list[Row]:
    return [
        json.loads(line)
        for line in (directory / "trials.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def report(directory: Path, pilot: bool, *, sample: bool = False) -> Row:
    manifest = json.loads((directory / "manifest.json").read_bytes())
    cases = locked(pilot, sample=sample)
    versions = {arm: SkillConfig(directory=POLICIES / arm).versions() for arm in ARMS}
    if (
        manifest["model"] != "deepseek-flash"
        or manifest["profile"] != "human"
        or manifest["live"] is not True
        or manifest["repeat"] != 3
        or manifest["files"] != {p.name: file_hash(p) for p in inputs(pilot)}
        or manifest["cases"] != [c.case_id for c in cases]
        or manifest["versions"] != versions
    ):
        raise ValueError("实验清单、模型、技能或题库版本不匹配")
    rows = load_rows(directory)
    version = manifest.get("scoring_version")
    if pilot and not version and manifest["git_sha"] == "bdeefa6f018ce53b706141fe08081ae982611c79":
        version = "v3.2-edit-goals"  # 只读复算首轮成本小试的原始分数
    elif version != SCORING_VERSION:
        raise ValueError("评分版本不同")
    reviewed_rows(cases, rows, manifest["ledger"], version)
    results = paired(rows)
    legacy = object()  # 只允许两边都未登记的完整历史批次，显式 null 不算旧版。
    if manifest.get("interaction_version", legacy) != results.get("interaction_version", legacy):
        raise ValueError("清单与试次的局改交互协议不符")
    if not pilot:
        results["by_group"] = {
            p.stem: paired([r for r in rows if r["case_id"].startswith(f"biz-{p.stem}-")])["arms"]
            for p in inputs(False)
        }
    return {
        **results,
        "delivery_gaps": delivery_gaps(cases, rows),
        "suite": "pilot" if pilot else "business305-sample10" if sample else "business305",
        "model": manifest["model"],
        "scoring_version": version,
        "base_commit": manifest["git_sha"],
        "manifest_sha256": file_hash(directory / "manifest.json"),
        "trials_sha256": file_hash(directory / "trials.jsonl"),
        "provider": read_traces(directory, rows, manifest["git_sha"]),
    }
