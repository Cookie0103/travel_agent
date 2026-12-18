"""在明确可互换的步行候选中，从配对回放学习先核实哪一个。"""

from dataclasses import dataclass, replace
from math import ceil

from eval.evolve.edit_replay import Result, ordered_replay
from eval.evolve.walk_policy import required_pace
from eval.evolve.walk_world import Gaps, Point, WalkCase, development

type Locations = tuple[Point, Point, Point, Point]


def pressure(gaps: Gaps, points: Locations | None) -> tuple[float, float] | None:
    if not points or len(set(points)) != 4:
        return None
    start, end, a, b = points
    first = required_pace(gaps, (start, end, a))
    second = required_pace(gaps, (start, end, b))
    return (max(first), max(second)) if first and second else None


@dataclass(frozen=True)
class Choice:
    max_second: int | None = None
    advantage: int = 0

    def matches(self, speeds: tuple[float, float]) -> bool:
        first, second = speeds
        return (
            self.max_second is not None
            and second <= self.max_second
            and first > second
            and first - second >= self.advantage
        )

    def swap(
        self,
        gaps: Gaps,
        points: Locations | None,
        *,
        transport: str | None,
        interchangeable: bool = False,
    ) -> bool:
        # 明确许可是硬条件，不能通过调参覆盖。缺位置、用户点名或单一候选不参与。
        if interchangeable is not True or transport != "walk":
            return False
        speeds = pressure(gaps, points)
        return speeds is not None and self.matches(speeds)


def attempt(case: WalkCase, swap: bool, budget: int) -> Result:
    return ordered_replay(case.scene, (False, False), budget, "walk", swap=swap)


@dataclass(frozen=True)
class Trial:
    speeds: tuple[float, float]
    gain: int
    lost: bool
    cost: int


def _trial(case: WalkCase, speeds: tuple[float, float]) -> Trial:
    gain = cost = 0
    lost = False
    for budget in (2, 3, 4):
        a = attempt(case, False, budget)
        b = attempt(case, True, budget)
        delta = int(b.outcome == "edited") - int(a.outcome == "edited")
        if budget == 3:
            gain = delta
        cost += b.queries - a.queries
        lost |= delta < 0 or b.queries > a.queries
    return Trial(speeds, gain, lost, cost)


def development_with_failures() -> tuple[WalkCase, ...]:
    # V2 验收结束后才能把这批数据转入 V3 开发，不能再用于论证泛化。
    from eval.evolve.walk_challenge import challenge

    return development() + tuple(item for group in challenge().values() for item in group)


def shifted(case: WalkCase) -> WalkCase:
    """同一时隙，原首选两段各快五分钟、另一家各慢五分钟。反例只有否决权。"""
    (a, b), (c, d) = case.scene.legs
    return replace(
        case, scene=replace(case.scene, legs=((max(1, a - 5), max(1, b - 5)), (c + 5, d + 5)))
    )


def fit_choice(cases: tuple[WalkCase, ...] | None = None, *, guard: bool = True) -> Choice:
    """阈值来自可救回的开发场景，任何一次失去原成功或多用查询都会淘汰规则。"""
    trials = []
    for case in development_with_failures() if cases is None else cases:
        pair = pressure(case.scene.gaps, case.points)
        if pair and pair[0] > pair[1]:
            trial = _trial(case, pair)
            if guard and not trial.lost and _trial(shifted(case), pair).lost:
                trial = replace(trial, lost=True)
            trials.append(trial)
    options = set()
    for t in trials:
        if t.gain > 0:
            a, b = t.speeds
            options.add(Choice(ceil(b / 5) * 5, 0))
            options.add(Choice(ceil(b / 5) * 5, int((a - b) // 5) * 5))
    best = Choice()
    rank = (0, 0, 0, 0, 0)
    for rule in options:
        affected = [t for t in trials if rule.matches(t.speeds)]
        if any(t.lost for t in affected):
            continue
        gain = sum(t.gain for t in affected)
        if gain < 2:
            continue
        score = (
            gain,
            -sum(t.cost for t in affected),
            int(rule.advantage == 0),
            -(rule.max_second or 0),
            rule.advantage,
        )
        if score > rank:
            rank, best = score, rule
    return best
