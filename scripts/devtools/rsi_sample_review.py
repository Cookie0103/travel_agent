"""P-359 单次开发采样的只读复核。决策前输入用于学习，交付回执只用于核验。"""

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.domain.catalog import Place
from backend.providers.claude_agent.budget import SAMPLE_BATCH, SAMPLE_CAP, SAMPLE_START
from backend.services.decision_archive import Decision
from eval.evolve import stage_evolution as evolution
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from eval.v3.decision_sample import DIRECTORY, IDS, restore
from eval.v3.phase2_split import Split
from eval.v3.score import SCORING_VERSION
from eval.v3.stage_replay import CheckedStage
from eval.v3.user import DEFAULT_PICK_TEXT

type Row = dict[str, Any]

EVIDENCE = ROOT / "docs/phase2/evidence/monthly"
REGISTRATION = "c9e3c1d795e12e70424f977ec39f2670e1af11406db1d6a9d16d55762fadf162"
IMPLEMENTATION = "25f388ec429606b5c79e4e9be236cf6e3ecd38eef483139e8ad415f3d88d4f12"
FREEZE = "0eeb20b49072f08760889c4e4490379eeea7bb17058253a77012884009f6fa46"
REQUEST = hashlib.sha256("条件都齐了，请按选好的酒店直接给我行程草稿。".encode()).hexdigest()


def reference() -> Row:
    path = EVIDENCE / "handoff12.json"
    if file_hash(path) != "9e0a3bc87803c36ac20b1f7478be364b4ec8befd6cb62ccd24ea0bb29a3e4208":
        raise ValueError("P-338 参照变化")
    by_source: dict[str, dict[int, bool]] = defaultdict(dict)
    failures = []
    for row in json.loads(path.read_bytes())["trials"]:
        if row["arm"] != "legacy":
            continue
        by_source[row["case_id"]][row["repeat"]] = row["success"]
        if not row["success"]:
            failures.append({code.replace("-", "_") for code in row["failed_checks"]})
    if len(by_source) != 12 or any(set(t) != {1, 2, 3} for t in by_source.values()):
        raise ValueError("历史重复号不全")
    wins = Counter(sum(t.values()) for t in by_source.values())
    matched = [f for f in failures if {"draft_min_places", "draft_no_conflict"} <= f]
    return dict(
        source="P-338 legacy",
        wins=[wins[i] for i in range(4)],
        failed=len(failures),
        multiple=sum(len(f) > 1 for f in failures),
        coverage_and_conflict=len(matched),
        also_no_draft=sum("draft_exists" in f for f in matched),
    )


@dataclass
class Ledger:
    requests: int = 42680
    total: Decimal = SAMPLE_START

    def accept(self, path: Path) -> Row:
        initial = json.loads(path.with_suffix(".started").read_bytes())
        row: Row = json.loads(path.with_suffix(".result").read_bytes())
        cost = Decimal(row["cost_cny"])
        usage = row["party_observation"]
        if (
            initial != {"count": self.requests, "total": str(self.total)}
            or row["case_id"] != path.stem
            or row["trial"] != 1
            or row["paid_stage"] != SAMPLE_BATCH
            or row["scoring_version"] != SCORING_VERSION
            or row["infra_error"]
            or row["memory_unavailable"]
            or row["memory_responses"] != row["memory_expected"]
            or row["memory_max_tokens_stops"]
            or row["memory_missing_stop_reason"]
            or usage["max_tokens_stops"]
            or usage["missing_stop_reason"]
            or row["requests"] != row["memory_requests"] + usage["observed_requests"]
            or row["requests"] <= 0
            or cost <= 0
            or self.total + cost != Decimal(row["ledger_after"])
            or self.total + cost > SAMPLE_CAP
        ):
            raise ValueError("不是同批已对账的完整试次")
        self.requests += row["requests"]
        self.total += cost
        return dict(
            case=path.stem,
            requests=row["requests"],
            cost_cny=str(cost),
            draft_exists=row["draft_exists"],
            inputs_sha256=file_hash(path),
            result_sha256=file_hash(path.with_suffix(".result")),
        )


def exclusion(decision: Decision) -> str | None:
    if decision.existing_plan or decision.original is None:
        return "not_initial"
    if decision.utterance_sha256 == hashlib.sha256(DEFAULT_PICK_TEXT.encode()).hexdigest():
        return "hotel_selection_only"
    if decision.utterance_sha256 != REQUEST:
        return "no_explicit_draft_request"
    if not decision.checks:
        return "no_validation"
    proposed = decision.original
    actual = decision.checks[0].proposal
    if (
        proposed.expected_revision != actual.expected_revision
        or proposed.items != actual.items
        or ((proposed.hotel_evidence_id or proposed.hotel_stays) and proposed != actual)
    ):
        return "different_input"
    return None


def first_input(path: Path, row: Row) -> CheckedStage | None:
    pairs = [json.loads(line) for line in path.read_bytes().splitlines()]
    stages = [(turn, Decision.model_validate(d)) for turn, d in pairs if d.get("patch") is None]
    row.update(
        patches=len(pairs) - len(stages),
        stage_calls=len(stages),
        checks=sum(len(d.checks) for _, d in stages),
        verified=0,
        resolved_by_builtin=0,
        exclusion="no_stage",
    )
    selected = None
    for i, (turn, decision) in enumerate(stages):
        checks = [restore(decision, j) for j in range(len(decision.checks))]
        row["verified"] += len(checks)
        if (
            checks
            and checks[0].report.status == "conflict"
            and checks[-1].report.status != "conflict"
        ):
            row["resolved_by_builtin"] += 1
        if i == 0:
            row.update(first_turn=turn, exclusion=exclusion(decision))
            if checks:
                row["first_check"] = checks[0].report.status
                row["last_check_in_first_call"] = checks[-1].report.status
                if row["exclusion"] is None:
                    selected = checks[0]
    row["eligible_initial"] = selected is not None
    return selected


def read_split(split: Split, ledger: Ledger) -> tuple[list[Row], list[evolution.Example]]:
    rows: list[Row] = []
    examples: list[evolution.Example] = []
    for case in IDS[split]:
        path = DIRECTORY / split / f"{case}.inputs"
        row = ledger.accept(path)
        stage = first_input(path, row)
        if stage is not None:
            row["example"] = len(examples)
            examples.append((stage, ()))
        rows.append(row)
    return rows, examples


def evaluate(
    examples: list[evolution.Example], policy: evolution.Policy, rows: list[Row]
) -> list[Row]:
    changed = []
    for index, (stage, extra) in enumerate(examples):
        proposal = evolution.propose(stage, extra, policy)
        if proposal != stage.state.proposal:
            after = replace(stage.state, proposal=proposal).replay()
            builtin = next(r["last_check_in_first_call"] for r in rows if r.get("example") == index)
            changed.append(
                dict(example=index, before=stage.report.status, builtin=builtin, after=after.status)
            )
    return changed


def rain_diagnostic(path: Path) -> Row | None:
    """仅作事后归因。检查本次归档能支持的室内备选，不推断供应商全量。"""
    for line in path.read_bytes().splitlines():
        turn, payload = json.loads(line)
        decision = Decision.model_validate(payload)
        if decision.patch is not None:
            continue
        if not decision.checks:
            return None
        first, last = decision.checks[0], decision.checks[-1]
        unresolved = [
            c.subject
            for c in last.report.checks
            if c.code == "rain_plan" and c.status != "verified"
        ]
        if not unresolved:
            return None
        places = {
            r.evidence_id: Place.model_validate(r.value)
            for r in (*decision.available, *last.records)
            if r.kind == "place"
        }
        planned = {places[item.place_evidence_id].place_id for item in last.proposal.items}
        others = {p.place_id for p in places.values() if p.place_id not in planned and p.indoor}
        missing = duplicate = 0
        for index, item in enumerate(last.proposal.items):
            if f"item:{index}" not in unresolved:
                continue
            key = item.rain_alternative_place_evidence_id
            missing += key is None
            duplicate += key is not None and places[key].place_id in planned
        return dict(
            case=path.stem,
            turn=turn,
            first_conflicts=sorted({c.code for c in first.report.checks if c.status == "conflict"}),
            unresolved=len(unresolved),
            missing=missing,
            already_planned=duplicate,
            distinct_archived=len({p.place_id for p in places.values()}),
            distinct_planned=len(planned),
            unused_indoor=len(others),
        )
    return None


def review() -> Row:
    manifest = DIRECTORY / "registration.json"
    if file_hash(manifest) != REGISTRATION or file_hash(Path(evolution.__file__)) != IMPLEMENTATION:
        raise ValueError("采样登记或冻结排程实现变化")
    ledger = Ledger()
    reflection, train = read_split("reflection", ledger)
    frozen, history = evolution.search(train)
    snapshot = dict(
        implementation=IMPLEMENTATION,
        reflection=reflection,
        history=history,
        triggers=sorted(frozen.triggers),
    )
    if (
        hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest() != FREEZE
        or file_hash(DIRECTORY / "reflection.freeze") != FREEZE
    ):
        raise ValueError("反思输入或触发条件与打开验证前的冻结记录不符")
    validation, test = read_split("validation", ledger)
    return dict(
        historical=reference(),
        registration_sha256=REGISTRATION,
        candidate_sha256=IMPLEMENTATION,
        freeze_sha256=FREEZE,
        reflection=reflection,
        search=history,
        frozen_triggers=sorted(frozen.triggers),
        validation=validation,
        changes=dict(
            reflection=evaluate(train, frozen, reflection),
            validation=evaluate(test, frozen, validation),
        ),
        rain_diagnostics=[
            result
            for part in IDS
            for case in IDS[part]
            if (result := rain_diagnostic(DIRECTORY / part / f"{case}.inputs"))
        ],
        requests=ledger.requests - 42680,
        cost_cny=str(ledger.total - SAMPLE_START),
        ledger_after=str(ledger.total),
        formal_trials=0,
        decision="offline_only",
        blocks=["no_paired_full_journey_repair_evidence"],
    )
