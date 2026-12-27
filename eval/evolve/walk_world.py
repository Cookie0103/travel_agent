"""仅用于开发的步行换馆起点。行程和用时均为合成数据，不假定地图直线即真实路线。"""

from dataclasses import dataclass
from math import ceil, cos, radians
from random import Random

from eval.evolve.edit_world import Scenario

type Point = tuple[float, float]
type Anchors = tuple[Point, Point, Point]
type Gaps = tuple[int, int]


@dataclass(frozen=True)
class WalkCase:
    scene: Scenario
    points: tuple[Point, Point, Point, Point]


def development() -> tuple[WalkCase, ...]:
    return tuple(_case(seed) for seed in range(5000, 6800))


def _case(seed: int) -> WalkCase:
    return with_detour(seed)[0]


def with_detour(seed: int) -> tuple[WalkCase, Gaps]:
    """保持旧抽样顺序，最后才为 B→馆、馆→A 两个新方向各抽一次用时。"""
    rng = Random(seed)
    # 交叉街区、绕行、出入口等候及小幅定位误差。先采样地点和空档，再计算用时。
    xy = [(rng.randint(-1600, 1600), rng.randint(-1600, 1600)) for _ in range(4)]
    gaps = (rng.randrange(10, 61, 5), rng.randrange(10, 61, 5))

    def point(index: int) -> Point:
        x, y = xy[index]
        return 35.01 + (y + rng.randint(-40, 40)) / 111000, 135.75 + (x + rng.randint(-40, 40)) / (
            111000 * cos(radians(35))
        )

    def minutes(stop: int, candidate: int) -> int:
        x, y = xy[stop]
        u, v = xy[candidate]
        return ceil((abs(u - x) + abs(v - y)) / rng.uniform(54, 100)) + rng.choice((0, 1, 2, 6, 12))

    points = (point(0), point(1), point(2), point(3))
    legs = tuple((minutes(0, i), minutes(1, i)) for i in (2, 3))
    original = WalkCase(Scenario(seed, "京都", gaps, legs), points)
    return original, (minutes(1, 2), minutes(2, 0))
