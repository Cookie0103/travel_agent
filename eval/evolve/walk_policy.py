"""仅离线。由成对回放生成候选，形参不包含题号、真实耗时、原始轨迹或评分。"""

from dataclasses import dataclass, replace
from math import ceil, isfinite

from backend.domain.geo import haversine_m
from eval.evolve.edit_replay import ordered_replay
from eval.evolve.walk_world import Anchors, Gaps, WalkCase, development


def required_pace(gaps: Gaps, points: Anchors | None) -> tuple[float, float] | None:
    """直线距离除以空档。只用来选先查哪一段，不能代替供应商路段。"""
    if (
        not points
        or min(gaps) <= 0
        or any(
            not isfinite(lat)
            or not isfinite(lng)
            or abs(lat) > 90
            or abs(lng) > 180
            or (lat == lng == 0)
            for lat, lng in points
        )
    ):
        return None
    before, after, place = points
    return (haversine_m(*before, *place) / gaps[0], haversine_m(*place, *after) / gaps[1])


def pace_first(gaps: Gaps, points: Anchors) -> bool:
    pace = required_pace(gaps, points)
    return pace is not None and pace[1] > pace[0]


@dataclass(frozen=True)
class Rule:
    min_outbound: int | None = None
    max_inbound: int | None = None

    def matches(self, pace: tuple[float, float]) -> bool:
        return (
            self.min_outbound is not None
            and pace[1] >= self.min_outbound
            and (self.max_inbound is None or pace[0] <= self.max_inbound)
        )

    def outbound_first(self, gaps: Gaps, points: Anchors | None, *, transport: str | None) -> bool:
        if transport != "walk" or self.min_outbound is None:
            return False
        pace = required_pace(gaps, points)
        return pace is not None and self.matches(pace)


@dataclass(frozen=True)
class Pair:
    pace: tuple[float, float]
    gain: int
    cost: int
    stress: bool


def _measure(case: WalkCase, *, stress: bool = False) -> Pair:
    """同样三次机会，逐条从决策前副本分叉。只改首选馆顺序，保留备选原顺序。"""
    scene = case.scene
    pace = required_pace(scene.gaps, case.points[:3])
    assert pace is not None
    base = ordered_replay(scene, (False, False), 3, "walk")
    trial = ordered_replay(scene, (True, False), 3, "walk")
    return Pair(
        pace,
        int(trial.outcome == "edited") - int(base.outcome == "edited"),
        trial.queries - base.queries,
        stress,
    )


def _twin(case: WalkCase) -> WalkCase:
    """压力假设，入口绕行、出口有近路、定位误差合计至多 150 米。仅在开发集生成。"""
    scene = case.scene
    _, after, place, _ = case.points
    direct = max(1, ceil((haversine_m(*place, *after) - 150) / 110))
    legs = ((scene.legs[0][0] + 30, direct), scene.legs[1])
    return replace(case, scene=replace(scene, legs=legs))


def _select(pairs: list[Pair]) -> Rule:
    # 只从真实救回的开发输入取切分点。按十米/分钟量化，最多两个条件。
    wins = {
        (int(p.pace[1] // 10) * 10, ceil(p.pace[0] / 10) * 10)
        for p in pairs
        if not p.stress and p.gain > 0
    }
    options = {Rule(out, bound) for out, inc in wins for bound in (None, inc)}
    best = Rule()
    rank = (0, 0, 0, 0, 0)
    for rule in options:
        affected = [p for p in pairs if rule.matches(p.pace)]
        if any(p.gain < 0 or p.cost > 0 for p in affected):
            continue
        normal = [p for p in affected if not p.stress]
        gains = sum(p.gain for p in normal)
        if gains < 2:
            continue
        score = (
            gains,
            -sum(p.cost for p in normal),
            int(rule.max_inbound is None),
            rule.min_outbound or 0,
            -(rule.max_inbound or 0),
        )
        if score > rank:
            rank, best = score, rule
    return best


def search(cases: tuple[WalkCase, ...]) -> tuple[Rule, Rule]:
    natural = [_measure(case) for case in cases]
    first = _select(natural)
    if first.min_outbound is None:
        return first, first
    # 对自然样本与每个匹配的逆向变体共同验收，不能只学习成功轨迹。
    twins = [_measure(_twin(case), stress=True) for case in cases]
    return first, _select(natural + twins)


def fit(cases: tuple[WalkCase, ...] | None = None) -> Rule:
    return search(development() if cases is None else cases)[1]
