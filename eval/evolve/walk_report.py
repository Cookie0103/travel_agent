"""盲测一条冻结的换馆查询规则，输出可复查的逐族配对结果。"""

import json
from dataclasses import asdict
from hashlib import sha256
from math import ceil

from eval.core import paired
from eval.evolve.edit_replay import Result, ordered_replay
from eval.evolve.walk_choice import Choice, development_with_failures, fit_choice, pressure
from eval.evolve.walk_policy import Rule, pace_first, search
from eval.evolve.walk_world import WalkCase, development

type Scores = dict[str, dict[str, int]]
type Reports = dict[str, dict[str, Scores]]


def _summary(base: list[Result], runs: list[Result], triggers: int) -> dict[str, int]:
    changes = [
        int(b.outcome == "edited") - int(a.outcome == "edited")
        for a, b in zip(base, runs, strict=True)
    ]
    return {
        "n": len(runs),
        "reverse": triggers,
        "edited": sum(r.outcome == "edited" for r in runs),
        "wins": changes.count(1),
        "losses": changes.count(-1),
        "queries": sum(r.queries for r in runs),
        "more_queries": sum(a.queries < b.queries for a, b in zip(base, runs, strict=True)),
        "p95": sorted(r.queries for r in runs)[ceil(0.95 * len(runs)) - 1],
    }


def compare(
    cases: tuple[WalkCase, ...],
    rule: Rule | Choice,
    budget: int,
    *,
    interchangeable: bool = False,
    pairs: list[tuple[int, Result, Result]] | None = None,
) -> Scores:
    arms = ("inbound", "tight" if isinstance(rule, Rule) else "lower_pressure", "pace", "candidate")
    runs: dict[str, list[Result]] = {arm: [] for arm in arms}
    triggers = dict.fromkeys(arms, 0)
    for case in cases:
        s = case.scene
        anchors = case.points[:3]
        # 每个动作由是否换馆序和是否先查去程组成。地点身份随原始索引保留。
        if isinstance(rule, Choice):
            speeds = pressure(s.gaps, case.points)
            heuristic = (interchangeable and speeds is not None and speeds[1] < speeds[0], False)
            selected = (
                rule.swap(s.gaps, case.points, transport="walk", interchangeable=interchangeable),
                False,
            )
        else:
            heuristic = (False, s.gaps[0] > s.gaps[1])
            selected = (False, rule.outbound_first(s.gaps, anchors, transport="walk"))
        orders = ((False, False), heuristic, (False, pace_first(s.gaps, anchors)), selected)
        results = {
            (swap, rev): ordered_replay(s, (rev, False), budget, "walk", swap=swap)
            for swap, rev in set(orders)
        }
        if pairs is not None:
            pairs.append((s.seed, results[orders[0]], results[selected]))
        for arm, order in zip(arms, orders, strict=True):
            runs[arm].append(results[order])
            triggers[arm] += int(any(order) and results[order].queries > 0)
    return {arm: _summary(runs["inbound"], runs[arm], triggers[arm]) for arm in arms}


def decision(groups: Reports) -> str:
    gained = 0
    for budgets in groups.values():
        for budget, arms in budgets.items():
            left, right = arms["inbound"], arms["candidate"]
            if (
                right["losses"]
                or right["more_queries"]
                or right["queries"] > left["queries"]
                or right["p95"] > left["p95"]
            ):
                return "keep_baseline"
            if budget == "3":
                gained += right["wins"]
    return "manual_review" if gained >= 2 else "keep_baseline"


def digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _evidence(rows: list[tuple[int, Result, Result]]) -> dict[str, object]:
    # V3 每条记录来自一个独立种子。V2 反向双生对不参与这个区间。
    def trial(seed: int, result: Result) -> paired.Trial:
        return paired.Trial(str(seed), 1, result.outcome == "edited", float(result.queries))

    comparison = paired.compare(
        [trial(seed, a) for seed, a, _ in rows], [trial(seed, b) for seed, _, b in rows]
    )
    return {
        "paired_at_3": asdict(comparison),
        "changed_at_3": [
            {"seed": seed, "before": asdict(a), "after": asdict(b)}
            for seed, a, b in rows
            if a.outcome != b.outcome or a.queries != b.queries
        ],
    }


def experiment(*, interchangeable: bool = False) -> dict[str, object]:
    first: Rule | Choice
    frozen: Rule | Choice
    if interchangeable:
        training = development_with_failures()
        first = fit_choice(training, guard=False)
        frozen = fit_choice(training)
    else:
        training = development()
        first, frozen = search(training)
    fingerprint = digest(asdict(frozen))
    if interchangeable:
        from eval.evolve.walk_validation import validation

        groups = validation()
    else:
        from eval.evolve.walk_challenge import challenge

        groups = challenge()
    ids = [case.scene.seed for cases in groups.values() for case in cases]
    if len(ids) != len(set(ids)) or set(ids).intersection(c.scene.seed for c in training):
        raise ValueError("场景种子重叠")
    rows: list[tuple[int, Result, Result]] = []
    results = {
        name: {
            str(b): compare(
                cases,
                frozen,
                b,
                interchangeable=interchangeable,
                pairs=rows if b == 3 and interchangeable else None,
            )
            for b in (2, 3, 4)
        }
        for name, cases in groups.items()
    }
    return {
        "version": 3 if interchangeable else 2,
        "equivalent_options": interchangeable,
        "candidate": asdict(frozen),
        "candidate_sha256": fingerprint,
        "development_sha256": digest([asdict(s) for s in training]),
        "initial": asdict(first),
        "development_before": compare(training, first, 3, interchangeable=interchangeable),
        "development_after": compare(training, frozen, 3, interchangeable=interchangeable),
        "input_sha256": {k: digest([asdict(s) for s in v]) for k, v in groups.items()},
        "groups": results,
        "decision": decision(results),
        **(_evidence(rows) if rows else {}),
    }


if __name__ == "__main__":
    print(
        json.dumps([experiment(), experiment(interchangeable=True)], ensure_ascii=False, indent=2)
    )
