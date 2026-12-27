"""复核原六轮策略的失败，按查询和用户授权分别报告两种后续动作。"""

import json
from hashlib import sha256

from eval.evolve.draft_trials import Runs, Trial
from eval.evolve.route_choice import Policy, choose
from eval.evolve.visit_window import Window, extend
from scripts.devtools.rsi_drafts import Outcomes, changes, check_arm
from scripts.devtools.rsi_pairs import EVIDENCE, Row
from scripts.devtools.rsi_routes import NORMAL, SLOW, _run, _samples

FRESH_NORMAL = range(9300000, 9300900)
FRESH_SLOW = range(9400000, 9400900)
LIMITS = {"previous": 2, "fixed": 4, "flexible": 3}


def branches(trial: Trial, policy: Policy) -> dict[str, tuple[bool, int]]:
    """先执行原动作，成功不再改。固定和允许提前是互斥的资源情景。"""
    via = choose(trial.draft, policy, allow_reroute=True)
    if via:
        first = _run(trial, True)
        flexible = first
    else:
        original, moved = extend(trial.draft, trial.quote, window=Window(trial.draft, 30))
        first = (original.accepted, original.queries)
        flexible = (moved.accepted, moved.queries)
    if first[0]:
        return dict.fromkeys(LIMITS, first)
    ok, extra = _run(trial, not via)
    return dict(previous=first, fixed=(ok, first[1] + extra), flexible=flexible)


def evaluate(seeds: range, policy: Policy, *, slow: bool) -> Row:
    observations: dict[str, Outcomes] = {k: {} for k in LIMITS}
    costs = dict.fromkeys(LIMITS, 0)
    for seed in seeds:
        key = f"walk-{seed}"
        for trial in _samples(seed, slow):
            for arm, (passed, cost) in branches(trial, policy).items():
                if not 0 <= cost <= LIMITS[arm]:
                    raise ValueError("超出单份预算")
                observations[arm].setdefault(key, []).append(passed)
                costs[arm] += cost
    expected = {f"walk-{i}" for i in seeds}
    result: Row = {}
    base = observations["previous"]
    for arm, values in observations.items():
        row = Runs(values, costs[arm], ()).summary()
        check_arm(row, expected, LIMITS[arm])
        part: Row = {k: v for k, v in row.items() if k not in ("wins", "outcomes")}
        part["digest"] = sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
        if arm != "previous":
            delta = changes(base, values, intervals=True)
            part.update(
                gained=len(delta["gained"]),
                lost=delta["lost"],
                interval=delta["interval_95_pp"],
                gained_by_wins=[
                    sum(sum(base[k]) == i and all(values[k]) for k in expected) for i in range(3)
                ],
            )
            if (
                delta["lost"]
                or sum(part["gained_by_wins"]) != part["stable"] - result["previous"]["stable"]
            ):
                raise ValueError("原有成功被替换或转稳统计错误")
        result[arm] = part
    return result


def report() -> Row:
    source = (EVIDENCE / "route-choice.json").read_bytes()
    if (
        sha256(source).hexdigest()
        != "dea5d178c8ff73d1f805d2979a58fdc83840767dfe1e620e570c724c5128529e"
    ):
        raise ValueError("P-362 冻结记录有变化")
    old = json.loads(source)
    policy = tuple((a, b) for a, b in old["policy"])
    samples: Row = {}
    for name, seeds, slow in (
        ("normal", NORMAL, False),
        ("slow", SLOW, True),
        ("fresh_normal", FRESH_NORMAL, False),
        ("fresh_slow", FRESH_SLOW, True),
    ):
        data = evaluate(seeds, policy, slow=slow)
        if name in old and any(
            data["previous"][k] != v for k, v in old[name]["arms"]["after"].items()
        ):
            raise ValueError("原结果未复现")
        samples[name] = data
    return dict(
        scope="synthetic_route_feedback",
        policy=policy,
        groups=samples,
        decision="offline_only",
        blocks=["missing_real_pairs"],
    )
