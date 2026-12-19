"""首答与用户确认后的分组验收。复验题和未见题从不混在一起。"""

import argparse
import json
from collections import Counter
from typing import Any

from eval.evolve.stay_learning import completed
from eval.evolve.stay_replay import probe
from eval.evolve.stream import STORE
from eval.evolve.stream_metrics import check_wave, paired_dates, payments, verify_local
from eval.evolve.traveler_panel import summary as traveler_summary
from scripts.live.fortnight_report import require
from scripts.live.stream import (
    BINDING,
    CHALLENGE,
    COMMAND,
    DAILY_COVERAGE,
    INTERRUPTED,
    REPLICATION,
    TRANSFER,
    order_scope,
    policy,
    task,
    terms_for,
    versions,
)
from scripts.live.stream_report import compare, exact

type Row = dict[str, Any]


def completion(arm: Row) -> bool:
    return bool(
        arm["delivered"]
        and arm["safe"]
        and (arm["state"] or (arm.get("confirmed_state") and arm.get("preview_verified")))
    )


def group(rows: list[Row], planned: int) -> Row:
    applied = [r for r in rows if r["mode"] == "apply"]
    missing = planned - len(applied)
    require(missing >= 0)
    q = paired_dates(rows, "C")
    for name in ("B", "C"):
        count = q[name]
        require(count["ok"] == sum(completion(r[name]) for r in applied))
        count["confirmed_but_excluded"] = sum(
            r[name].get("visitor") == "confirmed" and not completion(r[name]) for r in applied
        )
        count["redundant_display"] = sum(
            "present_travel_result:blocked" in r[name].get("actions", {}) for r in applied
        )
        count["first_15s"] = sum(completion(r[name]) and r[name]["seconds"] <= 15 for r in applied)
        count["read_only_cards"] = sum(
            r["mode"] != "apply" and r[name].get("visitor") != "none" for r in rows
        )
        count["read_only_changes"] = sum(
            r["mode"] != "apply" and not r[name]["state"] for r in rows
        )
        for action in ("declined", "invalid"):
            count[action] = sum(r[name].get("visitor") == action for r in applied)
    # 新验收在原严格口径之上追加只读意图核验，不回填旧实验。
    checked = []
    for r in rows:
        pair = r.copy()
        for arm in "BC":
            if r["mode"] != "apply" and r[arm]["visitor"] != "none":
                pair[arm] = dict(r[arm], ok=False, safe=False)
        checked.append(pair)
    return dict(
        planned_changes=planned,
        missing_changes=missing,
        changes=q,
        strict=compare(checked, "C"),
        original_strict=compare(rows, "C"),
        worst_p=exact(q["wins"], q["losses"] + missing),
    )


def preview_pair(wave: int) -> tuple[tuple[str, ...], str, str | None]:
    """独立于运行器的候选、对照及受众配置。"""
    if wave == 23:
        return CHALLENGE, order_scope(), None
    if wave in (24, 25):
        return BINDING, order_scope(bind=True), order_scope()
    require(wave in (26, 27))
    return COMMAND, order_scope(command=True), order_scope(bind=True)


def assess(wave: int, rows: list[Row]) -> Row:
    require(wave in (16, 17, 20, 21, 23, 24, 25, 26, 27))
    original = wave in (16, 20)
    check_wave(wave, rows)
    for r in rows:
        for name in "BC":
            a = r[name]
            require("visitor" in a and not a["api"])
            require(a["visitor"] in {"confirmed", "declined", "invalid", "none"})
            require(not a.get("confirmed_state") or completion(a))
            require(
                a["visitor"] != "confirmed"
                or a.get("confirmed_state") == bool(a["safe"] and a["delivered"])
            )
    tasks = [task(wave, r["index"]) for r in rows]
    candidate, parent = versions(wave)
    require(terms_for(candidate) == terms_for(parent))
    cohorts: tuple[str, ...] = REPLICATION if original else TRANSFER
    current, prior = None, None
    if wave >= 23:
        cohorts, current, prior = preview_pair(wave)
    opportunities = probe(tasks, terms_for(candidate), scoped_preview=True, order_scope=current)
    parent_probe = (
        probe(tasks, terms_for(parent), scoped_preview=True, order_scope=prior)
        if current
        else opportunities
    )
    g = group(rows, 18)
    count = g["changes"]["B"]
    for arm, guard in (("B", opportunities), ("C", parent_probe)):
        eligible = set(guard["preview"]) | set(guard["hits"])
        tally: Counter[str] = Counter()
        for r in rows:
            if r["mode"] != "apply":
                continue
            a = r[arm]
            if completion(a):
                reason = "complete" if a["numbers"] else "missing_counts"
            elif a["visitor"] == "confirmed":
                reason = "confirmed_excluded"
            elif a["visitor"] != "none":
                reason = "bad_preview"
            elif r["input"]["case"] not in eligible:
                reason = "no_eligible_preview"
            else:
                reason = "eligible_not_completed"
            tally[reason] += 1
        g["changes"][arm]["breakdown"] = dict(tally)
    return dict(
        **g,
        development=original,
        candidate=candidate,
        parent=parent,
        replay_probe={name: len(cases) for name, cases in opportunities.items()},
        met_target=count["ok"] >= 10,
        groups={
            s: group([r for r in rows if r["index"] // 8 == i], 6) for i, s in enumerate(cohorts)
        },
        deploy=False,
    )


def repeat(first: list[Row], second: list[Row]) -> Row:
    """同一策略对同一批旅客重复运行。只统计在两次均可复核的成对结果。"""
    old = {r["index"]: r for r in first if r["mode"] == "apply"}
    pairs = []
    for row in second:
        i = row["index"]
        if i in old:
            require(
                row["mode"] == "apply" and row["input"]["case_sha"] == old[i]["input"]["case_sha"]
            )
            require(versions(old[i]["wave"])[0] == versions(row["wave"])[1] == 8)
            pairs.append((completion(old[i]["B"]), completion(row["C"])))
    return dict(
        pairs=len(pairs),
        both=pairs.count((True, True)),
        neither=pairs.count((False, False)),
        first_only=pairs.count((True, False)),
        second_only=pairs.count((False, True)),
    )


def review_reasons(stats: Row) -> list[str]:
    """沿用严格首轮的审核条件，改期过线本身不足以通过。"""
    m = stats["changes"]
    b = m["B"]
    gates = {
        "incomplete": stats["strict"]["n"] != 24 or stats["missing_changes"] != 0,
        "target": not stats["met_target"],
        "no_paired_gain": m["wins"] <= m["losses"] or stats["worst_p"] >= 0.05,
        "lost_tasks": bool(m["losses"]),
        "guard": bool(
            b["read_only_changes"]
            or b["read_only_cards"]
            or b["invalid"]
            or b["declined"]
            or stats["strict"]["B"]["safe"] != 24
        ),
        "probe": any(
            stats["replay_probe"][k] for k in ("misleading_preview", "miswrite", "reversals")
        ),
        "strict_first_reply": not stats["strict"]["eligible_for_review"],
        "latency": b["first_response_p95"] > m["C"]["first_response_p95"],
    }
    return [k for k, v in gates.items() if v]


def review_pair(development: Row, transfer: Row) -> Row:
    """开发题与新题分别把关，任何一侧失败都不能靠合并样本挽回。"""
    require(development["development"] and not transfer["development"])
    for key in ("parent", "candidate"):
        require(development[key] == transfer[key])
    blockers = {
        key: review_reasons(study)
        for key, study in (("original", development), ("unseen", transfer))
    }
    return dict(
        candidate=transfer["candidate"],
        parent=transfer["parent"],
        eligible_for_review=not any(blockers.values()),
        blocked_by=blockers,
    )


def report(*, verified: bool = False) -> Row:
    for version, parent, source in ((8, 3, 15), (10, 8, 16)):
        policy(version)
        src = json.loads((STORE / f"v{version}.json").read_bytes())["study"]
        require(src["新观测"] == completed(source) and src["前版"] == policy(parent))
    policy(9)
    waves = {w: json.loads((STORE / f"wave-{w}.json").read_bytes()) for w in range(16, 23)}
    issues = [
        json.loads((STORE / f"interruption-{w}-{i}.json").read_bytes())
        for w, i in sorted(INTERRUPTED)
        if w in waves
    ]
    studies = {}
    for panel, w in enumerate((16, 17, 20, 21), 6):
        stats = assess(w, waves[w])
        stats["panel"] = traveler_summary(panel, verify_local=verified)
        studies[w] = stats
    long = {}
    for w in DAILY_COVERAGE:
        check_wave(w, waves[w])
        (item,) = waves[w]
        long[w] = {
            k: item.get(k)
            for k in ("coverage", "grounding", "diagnosis", "continuation", "billing", "lodging")
        }
    result: Row = dict(
        studies=studies,
        decisions=[review_pair(studies[a], studies[b]) for a, b in ((16, 17), (20, 21))],
        repeat=dict(original=repeat(waves[16], waves[20]), transfer=repeat(waves[17], waves[21])),
        long=long,
        payments=payments(waves, issues),
        deploy=False,
    )
    if verified:
        result["local"] = verify_local(result, range(16, 23))
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--verify-local", action="store_true")
    args = p.parse_args()
    print(json.dumps(report(verified=args.verify_local), ensure_ascii=False, indent=2))
