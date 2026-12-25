"""固定端到端任务与相似性审计。不向被测 Agent 提供判据或者历史题。"""

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from itertools import combinations
from pathlib import Path
from typing import Any

from eval.v3.cases import ROOT, DbCheck, V3Case, load_cases
from eval.v3.phase2_split import ARCHIVE, DIRECTORY, digest, frozen_cases, registration

CASES = ROOT / "eval/cases"
SUITE = CASES / "business305"
PILOT = CASES / "business-pilot.jsonl"
LOCK = SUITE / "manifest.json"
COUNTS = {
    "plan": 55,
    "long": 35,
    "clarify": 30,
    "hotel": 35,
    "change": 35,
    "edit": 25,
    "weather": 25,
    "fault": 25,
    "memory": 20,
    "safety": 20,
}
LOCK_SHA = "93425904f8755a053e1d281a5fcb261fc89ac4f4d1231e2fc91d3591b4b62595"
PILOT_SHA = "4cadf9d0c8bf53852c191261efb4bace102d24c696c85bb96eb999d7b45f927f"


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inputs(pilot: bool) -> list[Path]:
    return [PILOT] if pilot else [SUITE / f"{name}.jsonl" for name in COUNTS]


def locked(pilot: bool, *, sample: bool = False) -> list[V3Case]:
    if pilot and sample:
        raise ValueError("独立成本小试与正式题分层抽样互斥")
    if not pilot and file_hash(LOCK) != LOCK_SHA:
        raise ValueError("305 题清单变化")
    files = {PILOT.name: PILOT_SHA} if pilot else json.loads(LOCK.read_bytes())["files"]
    cases = []
    for path in inputs(pilot):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != files[path.name]:
            raise ValueError(f"{path.name} 与冻结内容不符")
        tasks = load_cases(path, verified_text=raw.decode("utf-8"))
        if sample:
            tasks = [
                min(
                    tasks,
                    key=lambda c: hashlib.sha256(f"business305-v1:{c.case_id}".encode()).digest(),
                )
            ]
        cases.extend(tasks)
    return cases


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[\W_]+", "", text)


def shingles(text: str) -> set[str]:
    # 匿名化数字与城市，换日期、金额或城市的近似复写同样送审。
    value = re.sub(r"\d+|东京|東京|大阪|京都|奈良|札幌|福冈|福岡", "#", text)
    return {value[i : i + 3] for i in range(len(value) - 2)}


def speech(case: V3Case) -> str:
    return normalize("".join(step.say or "" for step in case.user_script))


def archive_text() -> dict[str, str]:
    previous = {
        c.case_id: speech(c) for c in [*frozen_cases("reflection"), *frozen_cases("validation")]
    }
    for line in (ARCHIVE / "p2_multiturn.jsonl").read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        previous[entry["case_id"]] = normalize(
            "".join(s.get("say") or "" for s in entry["user_script"])
        )
    for path in sorted([*CASES.glob("stream-*.json"), *CASES.glob("fortnight-*.json")]):
        data = json.loads(path.read_bytes())
        for entry in data if isinstance(data, list) else data["probes"]:
            previous[f"{path.stem}/{entry['id']}"] = normalize(
                entry.get("message") or "".join(entry["turns"])
            )
    return previous


def similarity(current: dict[str, str], previous: dict[str, str] | None = None) -> dict[str, Any]:
    left = {k: shingles(t) for k, t in current.items()}
    right = left if previous is None else {k: shingles(t) for k, t in previous.items()}
    pairs: Iterable[tuple[str, str]] = (
        combinations(left, 2) if previous is None else ((x, y) for x in left for y in right)
    )
    top = 0.0
    review = []
    for a, b in pairs:
        common = len(left[a] & right[b])
        ratio = common / max(1, len(left[a]) + len(right[b]) - common)
        top = max(top, ratio)
        if ratio >= 0.60:
            review.append([a, b, round(ratio, 4)])
    return {"max_jaccard": round(top, 4), "review_at_0.60": review}


def audit() -> dict[str, Any]:
    parts = registration(DIRECTORY / "split-manifest.json").splits
    old = [entry for part in parts.values() for entry in part.cases]
    ids = {c.case_id for c in old}
    seeds = {c.seed_id for c in old}
    hashes = {c.sha256 for c in old}
    pilot = locked(True)
    prior = archive_text()
    prior.update({c.case_id: speech(c) for c in pilot})
    seeds.update(c.seed_id for c in pilot if c.seed_id)
    ids.update(prior)
    if {p.stem for p in SUITE.glob("*.jsonl")} != set(COUNTS):
        raise ValueError("分组不齐")
    cases = []
    stats = {}
    for group, size in COUNTS.items():
        path = SUITE / f"{group}.jsonl"
        tasks = load_cases(path)
        if [c.case_id for c in tasks] != [f"biz-{group}-{i:03d}" for i in range(1, size + 1)]:
            raise ValueError(f"{group} 题号或数量错误")
        if any(
            digest(json.loads(line), ascii_only=False) in hashes
            for line in path.read_text(encoding="utf-8").splitlines()
        ):
            raise ValueError("历史题内容重复")
        for c in tasks:
            assertions = {q.assert_ for q in c.hard_checks if isinstance(q, DbCheck)}
            if (
                not c.seed_id
                or c.seed_id in seeds
                or c.case_id in ids
                or not c.intent
                or c.requires_draft is None
                or c.fallback.policy != "stop"
                or not (c.world == "phase2" or c.fault)
                or "no_new_orders" not in assertions
                or (c.fault and not any(q.type == "turn_tool" and q.receipt for q in c.hard_checks))
                or ("plan_saved" if any(s.confirm_plan for s in c.user_script) else "no_plan_saved")
                not in assertions
                or any(re.fullmatch(r"validator_\w+_\d+", q.id) for q in c.hard_checks)
                or (
                    c.requires_draft
                    and (
                        "draft_no_conflict" not in assertions
                        or not any(q.type == "current_draft" for q in c.hard_checks)
                    )
                )
                or not speech(c)
            ):
                raise ValueError(f"{c.case_id} 身份、环境或判据不符")
        stats[group] = {
            "n": len(tasks),
            "seed_groups": len({c.seed_id for c in tasks}),
            "draft": sum(bool(c.requires_draft) for c in tasks),
            "preset": sum(c.setup is not None for c in tasks),
            "multi_message": sum(
                sum(bool(s.say) and not s.when for s in c.user_script) >= 2 for c in tasks
            ),
            "day_windows": sum(sum(q.type == "day_window" for q in c.hard_checks) for c in tasks),
        }
        cases.extend(tasks)
    content = {c.case_id: speech(c) for c in cases}
    frequency = Counter(content.values())
    history = set(prior.values())
    duplicates = [key for key, t in content.items() if t in history or frequency[t] > 1]
    if duplicates:
        raise ValueError(f"标准化用户全文重复 {duplicates}")
    return {
        "version": "business305-v1",
        "files": {p.name: file_hash(p) for p in inputs(False)},
        "tasks": len(cases),
        "seeds": len({c.seed_id for c in cases}),
        "groups": stats,
        "categories": dict(Counter(c.category for c in cases)),
        "overlap": {
            "identities_and_row_hashes_checked": len(old),
            "evolution_public_scripts": len(old) - parts["holdout"].count,
            "unavailable_holdout_scripts": parts["holdout"].count,
            "archived_and_pilot_scripts_including_public": len(prior),
            "duplicate_user_scripts": len(duplicates),
            "current_vs_previous": similarity(content, prior),
            "within_current": similarity(content),
        },
    }
