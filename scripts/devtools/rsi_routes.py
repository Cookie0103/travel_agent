"""P-362 合成专项。按开发来源选完策略再构建两组复验路网，不读取业务题库。"""

import json
from dataclasses import replace
from hashlib import sha256
from itertools import groupby

from eval.evolve.draft_recovery import DIRECT, recover
from eval.evolve.draft_trials import Runs, Trial, sample
from eval.evolve.route_choice import Observation, Policy, bucket, choose, fit
from eval.evolve.walk_world import Gaps, with_detour
from scripts.devtools.rsi_drafts import Outcomes, changes, check_arm
from scripts.devtools.rsi_pairs import Row
from scripts.devtools.rsi_stability import retry

DEVELOPMENT = range(5000, 5900)
NORMAL = range(9100000, 9100900)
SLOW = range(9200000, 9200900)


def _samples(source: int, slow: bool) -> tuple[Trial, ...]:
    case, via = with_detour(source)
    if slow:

        def delay(pair: Gaps) -> Gaps:
            return (6 * pair[0] + 4) // 5, (6 * pair[1] + 4) // 5

        legs = tuple(delay(pair) for pair in case.scene.legs)
        case = replace(case, scene=replace(case.scene, legs=legs))
        via = delay(via)
    return tuple(sample(case, i, detour_legs=via) for i in (1, 2, 3))


def _run(trial: Trial, via: bool) -> tuple[bool, int]:
    if via:
        accepted, queries, _ = retry(trial, adaptive=True)
    else:
        result = recover(trial.draft, trial.quote, DIRECT, budget=2)
        accepted, queries = result.accepted, result.queries
        if queries != len(result.attempted):
            raise ValueError("首尾查询与回执不匹配")
    if not 0 <= queries <= 2:
        raise ValueError("单份初稿超出两段上限")
    return accepted, queries


def _rounds(rows: list[Observation], policy: Policy) -> list[Row]:
    history = []
    for i in range(len(policy) + 1):
        wins = [
            sum(r.via if r.key in policy[:i] else r.direct for r in group)
            for _, group in groupby(rows, key=lambda r: r.source)
        ]
        history.append(
            dict(
                added=policy[i - 1] if i else None,
                stable=wins.count(3),
                covered=len(wins) - wins.count(0),
                passed=sum(wins),
            )
        )
    return history


def train() -> tuple[Policy, list[Row]]:
    rows = []
    for source in DEVELOPMENT:
        for trial in _samples(source, False):
            key = bucket(trial.draft)
            before, _ = _run(trial, False)
            after, _ = _run(trial, True) if key is not None else (before, 0)
            rows.append(Observation(source, key, before, after))
    policy = fit(rows)
    return policy, _rounds(rows, policy)


def evaluate(seeds: range, policy: Policy, *, slow: bool) -> Row:
    if not seeds or not set(seeds).isdisjoint(DEVELOPMENT):
        raise ValueError("复验与开发路网必须分离")
    before: Outcomes = {}
    after: Outcomes = {}
    observed: list[Observation] = []
    queries = [0, 0]
    switched = 0
    for seed in seeds:
        label = f"walk-{seed}"
        before[label] = []
        after[label] = []
        for trial in _samples(seed, slow):
            # 假设两臂都允许变更临时步行路线。首次查路前必须选定分支。
            switch = choose(trial.draft, policy, allow_reroute=True)
            switched += int(switch)
            for index, data in enumerate((before, after)):
                passed, cost = _run(trial, bool(index) and switch)
                data[label].append(passed)
                queries[index] += cost
            # 冻结后只分解六轮各自贡献，不回传给 fit。未切换的样例沿用原决策。
            observed.append(
                Observation(
                    seed,
                    bucket(trial.draft) if switch else None,
                    before[label][-1],
                    after[label][-1],
                )
            )
    arms = {}
    expected = {f"walk-{i}" for i in seeds}
    for i, (name, values) in enumerate((("before", before), ("after", after))):
        arm = Runs(values, queries[i], ()).summary()
        check_arm(arm, expected, 2)
        arms[name] = {k: v for k, v in arm.items() if k not in {"wins", "outcomes"}}
    diff = changes(before, after, intervals=True)
    return dict(
        arms=arms,
        by_round=_rounds(observed, policy),
        switched=switched,
        gained_stable=sum(all(after[k]) and not all(before[k]) for k in before),
        lost_stable=sum(all(before[k]) and not all(after[k]) for k in before),
        outcomes_sha256=sha256(json.dumps([before, after], sort_keys=True).encode()).hexdigest(),
        **diff,
    )


def report() -> Row:
    policy, history = train()
    normal = evaluate(NORMAL, policy, slow=False)
    slow = evaluate(SLOW, policy, slow=True)
    blocks = ["missing_real_pairs"]
    if any(part["lost"] for part in (normal, slow)):
        blocks.append("lost_draft")
    if any(part["gained_stable"] <= part["lost_stable"] for part in (normal, slow)):
        blocks.append("no_stable_gain")
    return dict(
        scope="synthetic_walk_drafts",
        development=history,
        policy=policy,
        normal=normal,
        slow=slow,
        decision="offline_only",
        blocks=blocks,
    )
