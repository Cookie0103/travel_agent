"""以冻结反思/验证清单和逐次试验为单位计算第三阶段关卡。"""

import argparse
import hashlib
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from statistics import mean
from typing import Any

from eval.commerce.parameters import load_parameters
from eval.core.jsonl import read_jsonl
from eval.core.paired import Trial, compare
from eval.evolve.cli import observation
from eval.v3.feedback_replay import check_outcomes, screen
from eval.v3.phase2_split import Split, frozen_cases, split_identity
from eval.v3.skill_health import expected_skills as expected_skills


def public_rows(directory: Path, split: Split) -> list[dict[str, Any]]:
    allowed, sha = split_identity(split)
    manifest = json.loads((directory / "manifest.json").read_bytes())
    if (
        manifest.get("case_split") != split
        or manifest.get("cases_sha256") != sha
        or set(manifest["cases"]) != allowed
        or manifest["repeat"] != 2
    ):
        raise ValueError("只接受指定公开题组完整的两遍运行")
    filename = directory / "trials-with-soft.jsonl"
    data = read_jsonl(filename if filename.is_file() else directory / "trials.jsonl")
    latest = {(row["case_id"], row["trial"]): row for row in data}
    if set(latest) != {(case, trial) for case in allowed for trial in (1, 2)}:
        raise ValueError("逐题逐遍缺行或题组不符")
    return list(latest.values())


def metrics(rows: list[dict[str, Any]], eligible: dict[str, set[str]]) -> dict[str, Any]:
    registry = load_parameters()
    failures: Counter[str] = Counter()
    hits: Counter[str] = Counter()
    expected: Counter[str] = Counter()
    scores, probabilities = [], []
    blocked: Counter[str] = Counter()
    for row in rows:
        failures.update(k for k, v in check_outcomes(row).items() if v == "fail")
        needed = eligible[row["case_id"]]
        loaded = {s["name"] for s in row["skills"]}
        expected.update(needed)
        hits.update(needed & loaded)
        blocked.update(v["code"] for v in row["rule_gate"]["violations"])
        value = observation(row, registry)
        scores.append(value.score)
        probabilities.append(value.probability)
    case_ids = {r["case_id"] for r in rows}
    return {
        "trials": len(rows),
        "passes": sum(r["success"] is True for r in rows),
        "pass2": sum(
            all(r["success"] is True for r in rows if r["case_id"] == case) for case in case_ids
        ),
        "cases": len(case_ids),
        "check_failures": dict(failures),
        "blocking": dict(blocked),
        "mean_business_jpy": mean(scores),
        "mean_probability": mean(probabilities),
        "skill_recall": {s: {"hit": hits[s], "eligible": n} for s, n in sorted(expected.items())},
        "infra": sum(r.get("infra_error") is not None for r in rows),
    }


def paired_target_changes(
    baseline: list[dict[str, Any]], candidate: list[dict[str, Any]], targets: set[str]
) -> dict[str, dict[str, Any]]:
    """按题号与遍次配对，解释目标修好后是否整题通过，以及同次新增了哪些失败。"""

    def keyed(rows: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
        entries = {(r["case_id"], r["trial"]): r for r in rows}
        if len(entries) != len(rows):
            raise ValueError("同一试验重复出现")
        return entries

    left, right = keyed(baseline), keyed(candidate)
    if left.keys() != right.keys():
        raise ValueError("候选与基线的题号或遍次不一致")
    report = {}
    for target in sorted(targets):
        changes: Counter[str] = Counter()
        new_failures: Counter[str] = Counter()
        repaired_and_passed = 0
        for key, old in left.items():
            new = right[key]
            if old.get("infra_error") or new.get("infra_error"):
                changes["infrastructure"] += 1
                continue
            before, after = check_outcomes(old), check_outcomes(new)
            if target not in before or target not in after:
                changes["unobserved"] += 1
                continue
            changes[f"{before[target]}_to_{after[target]}"] += 1
            if before[target] == "fail" and after[target] == "pass":
                repaired_and_passed += new["success"] is True
                new_failures.update(
                    name
                    for name, outcome in after.items()
                    if outcome == "fail" and before.get(name) == "pass"
                )
        report[target] = {
            "pairs": dict(changes),
            "repaired_and_trial_passed": repaired_and_passed,
            "new_check_failures_on_repaired_pairs": dict(new_failures),
        }
    return report


def decide(
    left: dict[str, Any],
    right: dict[str, Any],
    modifications: dict[str, list[str]],
    *,
    reflection: bool,
    lower: float,
) -> dict[str, Any]:
    def count(run: dict[str, Any], checks: set[str]) -> int:
        return sum(run["check_failures"].get(c, 0) for c in checks)

    targets = set().union(*map(set, modifications.values()))
    old, new = count(left, targets), count(right, targets)
    delta = right["passes"] - left["passes"]
    individual = {
        name: {"old": count(left, set(checks)), "new": count(right, set(checks))}
        for name, checks in modifications.items()
    }
    survivors = [name for name, pair in individual.items() if pair["new"] < pair["old"]]
    if reflection:
        gates = {
            "target_reduction_40pct": old > 0 and new * 5 <= old * 3,
            "loss_below_three": delta > -3,
            "surviving_modifications": bool(survivors),
        }
    else:
        recall = left["skill_recall"]

        def holds(skill: str) -> bool:
            a, b = recall[skill], right["skill_recall"][skill]
            return bool(b["eligible"] == a["eligible"] and b["hit"] >= a["hit"])

        gates = {
            "target_halved_and_drop_at_least_two": old - new >= 2 and new * 2 <= old,
            "no_pass_loss": delta >= 0,
            "clustered_lower_bound": lower >= -0.08,
            "no_blocking_increase": sum(right["blocking"].values())
            <= sum(left["blocking"].values()),
            "business_not_lower": right["mean_business_jpy"] >= left["mean_business_jpy"],
            "probability_not_lower": right["mean_probability"] >= left["mean_probability"],
            "existing_skill_recall": bool(recall) and all(holds(skill) for skill in recall),
        }
    return {
        "passed": all(gates.values()),
        "gates": gates,
        "old_target": old,
        "new_target": new,
        "pass_delta": delta,
        "individual": individual,
        "retained": survivors,
        "clustered_pass_difference_low": lower,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    screening = subs.add_parser("screen")
    screening.add_argument("baseline", type=Path)
    gate = subs.add_parser("gate")
    gate.add_argument("split", choices=("reflection", "validation"))
    for name in ("baseline", "candidate", "targets"):
        gate.add_argument(name, type=Path)
    for p in (gate, screening):
        p.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.action == "screen":
        report = screen(args.baseline)
    else:
        manifests = [
            json.loads((directory / "manifest.json").read_bytes())
            for directory in (args.baseline, args.candidate)
        ]
        base, candidate = manifests
        stage = "P3" if args.split == "reflection" else "P4"
        if (
            base.get("paid_stage") != stage + "-B1"
            or candidate.get("paid_stage") != stage + "-B2"
            or base.get("skills", {})
            != ({"record_reflection": True} if args.split == "reflection" else {})
            or not base.get("live")
            or base.get("local_model")
            or base.get("judge")
            or base.get("provider_model") != "deepseek-flash"
            or any(
                base.get(k) != candidate.get(k)
                for k in (
                    "paid_state",
                    "case_suite",
                    "provider_model",
                    "profile",
                    "local_model",
                    "live",
                    "judge",
                    "case_split",
                    "cases_sha256",
                    "repeat",
                )
            )
        ):
            raise ValueError("基线、候选或运行身份与分组不符")
        metadata = args.targets.read_bytes()
        registered = candidate.get("skills", {}).get("versions", {}).get("phase3-targets")
        if hashlib.sha256(metadata).hexdigest() != registered:
            raise ValueError("目标检查文件与实际运行的冻结候选不符")
        provenance = json.loads(metadata)
        if args.split == "reflection" and (
            provenance["reflection_run"] != base["run_name"]
            or provenance["reflection_trials_sha256"]
            != hashlib.sha256((args.baseline / "trials.jsonl").read_bytes()).hexdigest()
        ):
            raise ValueError("候选与实际反思基线不同源")
        if not provenance["targets"]:
            raise ValueError("候选包中没有过筛修改")
        left, right = (public_rows(d, args.split) for d in (args.baseline, args.candidate))
        eligible = {c.case_id: expected_skills(c) for c in frozen_cases(args.split)}

        def trials(rows: list[dict[str, Any]]) -> list[Trial]:
            return [
                Trial(r["case_id"], r["trial"], r["success"] is True, 0, r["seed_id"]) for r in rows
            ]

        paired = compare(trials(left), trials(right))
        a, b = metrics(left, eligible), metrics(right, eligible)
        result = decide(
            a,
            b,
            provenance["targets"],
            reflection=args.split == "reflection",
            lower=paired.pass_rate.low,
        )
        report = {
            "baseline": a,
            "candidate": b,
            "paired": asdict(paired),
            "target_changes": paired_target_changes(
                left, right, set().union(*map(set, provenance["targets"].values()))
            ),
            **result,
        }
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int(report.get("passed") is False)


if __name__ == "__main__":
    raise SystemExit(main())
