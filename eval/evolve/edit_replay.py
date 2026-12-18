"""离线学习换馆时优先核实哪一段。只输出对照和反例，不注册技能或写入运行时。"""

import json
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from itertools import product
from math import ceil
from uuid import UUID

from backend.domain.regional_rules import place_opening_state
from backend.domain.travel_request import Transport
from eval.evolve.edit_world import Scenario, generate, original, venue, verify

# None 固定查来程。整数阈值只读取已知时刻表，当来程比去程多出这些分钟时先查去程。
type Policy = int | None
BASELINE: Policy = None
TIGHT_FIRST = 1


@dataclass(frozen=True)
class Result:
    outcome: str
    queries: int
    events: tuple[str, ...]


def replay(scene: Scenario, policy: Policy, budget: int) -> Result:
    reverse = policy is not None and scene.gaps[0] - scene.gaps[1] >= policy
    return ordered_replay(scene, (reverse,) * len(scene.legs), budget)


def ordered_replay(
    scene: Scenario,
    reverse: tuple[bool, ...],
    budget: int,
    transport: Transport = "transit",
    *,
    swap: bool = False,
) -> Result:
    """顺序已经冻结再进入工具世界，不能将未查询的路段返回给决策器。"""
    content = original(scene)
    target = content.items[1]
    if target.locked:
        return Result("abstained", 0, ("locked",))
    events = []
    count = 0
    indices = range(len(scene.legs))
    for i in reversed(indices) if swap else indices:
        place = venue(scene, UUID(int=4 + i), target.start)
        state = place_opening_state(place, target.start, target.end)
        if state != "open":
            events.append(f"{i}/{state}")
            continue
        observations = {}
        for direction in (1, 0) if reverse[i] else (0, 1):
            if count >= budget:
                return Result("unresolved", count, (*events, "exhausted"))
            count += 1
            minutes = scene.observe(i, direction)
            status = (
                "unknown"
                if minutes is None
                else "gap"
                if minutes > scene.gaps[direction]
                else "fits"
            )
            events.append(f"{i}/{'out' if direction else 'in'}/{status}")
            if minutes is None or minutes > scene.gaps[direction]:
                break
            observations[direction] = minutes
        else:
            if verify(scene, content, i, observations, transport):
                return Result("edited", count, tuple(events))
            events.append(f"{i}/rejected")
    return Result("abstained", count, tuple(events))


def evaluate(scenes: tuple[Scenario, ...], policy: Policy, budget: int) -> dict[str, int]:
    baseline = [replay(s, BASELINE, budget) for s in scenes]
    runs = [replay(s, policy, budget) for s in scenes]
    deltas = [
        int(b.outcome == "edited") - int(a.outcome == "edited")
        for a, b in zip(baseline, runs, strict=True)
    ]
    return {
        "edited": sum(r.outcome == "edited" for r in runs),
        "abstained": sum(r.outcome == "abstained" for r in runs),
        "unresolved": sum(r.outcome == "unresolved" for r in runs),
        "wins": deltas.count(1),
        "losses": deltas.count(-1),
        "queries": sum(r.queries for r in runs),
        "p95": sorted(r.queries for r in runs)[ceil(0.95 * len(runs)) - 1],
    }


def learn(development: tuple[Scenario, ...], budget: int) -> Policy:
    # 失败归因限定在来程通过、去程超时，导致第二个候选缺额度的轨迹。
    thresholds = {
        s.gaps[0] - s.gaps[1]
        for s in development
        if (attempt := replay(s, BASELINE, budget)).events[:2] == ("0/in/fits", "0/out/gap")
        and attempt.outcome == "unresolved"
    }
    best = BASELINE
    baseline = evaluate(development, BASELINE, budget)
    prior = baseline
    for threshold in sorted(thresholds, reverse=True):
        score = evaluate(development, threshold, budget)
        if (
            score["losses"] == 0
            and score["wins"] > 0
            and score["queries"] <= baseline["queries"]
            and score["p95"] <= baseline["p95"]
            and score["wins"] > prior["wins"]
        ):
            best, prior = threshold, score
    return best


def stress(scenes: tuple[Scenario, ...]) -> tuple[Scenario, ...]:
    """独立于训练的偏移。首选场馆的来程遇到半小时延误，返程未受影响。"""
    return tuple(replace(s, legs=((s.legs[0][0] + 30, s.legs[0][1]), *s.legs[1:])) for s in scenes)


def counterexamples() -> tuple[Scenario, ...]:
    """反向边界例。首选馆来程晚五分钟、去程准点，另一个馆仍可选。"""
    return tuple(
        Scenario(4000 + i, "京都", (a, b), ((a + 5, b), (a - 5, b - 5)))
        for i, (a, b) in enumerate(product((35, 45, 55, 65), (10, 15, 20, 25, 30, 35)))
    )


def experiment(*, expanded: bool = False) -> dict[str, object]:
    development, audit = generate(0), generate(1000)
    candidate = learn(development, 3)
    policies = {"inbound": BASELINE, "tight": TIGHT_FIRST, "candidate": candidate}
    delayed = stress(audit)
    bounds = counterexamples()
    groups = {"delayed": delayed, "boundary": bounds}
    if expanded:
        groups["extended"] = tuple(s for i in range(2000, 3800, 120) for s in generate(i))
    reports = {
        key: {name: evaluate(scenes, p, 3) for name, p in policies.items()}
        for key, scenes in groups.items()
    }
    diagnostics = {
        str(b): {name: evaluate(audit, p, b) for name, p in policies.items()} for b in (2, 3, 4)
    }
    regressions = [
        key
        for key, report in {**diagnostics, **reports}.items()
        if report["candidate"]["losses"]
        or report["candidate"]["queries"] > report["inbound"]["queries"]
        or report["candidate"]["p95"] > report["inbound"]["p95"]
    ]
    return {
        "version": 1,
        "regression_groups": regressions,
        "decision": "keep_baseline"
        if regressions or not diagnostics["3"]["candidate"]["wins"]
        else "manual_review",
        "candidate": {
            "when": "inbound_gap_minus_outbound_gap_gte",
            "minutes": candidate,
            "then": "verify_outbound_first" if candidate is not None else "keep_baseline",
            "scope": "offline_only",
            "budget": 3,
        },
        "stress_tests": reports,
        "sha256": {
            key: sha256(
                json.dumps([asdict(s) for s in scenes], sort_keys=True).encode()
            ).hexdigest()
            for key, scenes in {"development": development, "audit": audit, **groups}.items()
        },
        "development": {name: evaluate(development, p, 3) for name, p in policies.items()},
        "diagnostics": diagnostics,
        "changes": [
            {
                "group": group,
                "scene": asdict(s),
                "before": asdict(a),
                "after": asdict(b),
            }
            for group, scenes in (("audit", audit), ("delayed", delayed), ("boundary", bounds))
            for s in scenes
            if (a := replay(s, BASELINE, 3)).outcome != (b := replay(s, candidate, 3)).outcome
        ],
    }


if __name__ == "__main__":
    print(json.dumps(experiment(expanded=True), ensure_ascii=False, indent=2))
