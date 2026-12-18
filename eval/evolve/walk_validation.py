"""独立的双馆步行评测。所有坐标与路况均为合成输入，未使用真实出行数据。"""

from random import Random

from eval.evolve.edit_world import Scenario
from eval.evolve.walk_world import WalkCase

type _Position = tuple[int, int]

# 城市内假想街区的中心及近似东西向比例尺，单位为百万分之一度。
_CENTRES = (
    ("福冈", 33_590_000, 130_400_000, 11),
    ("京都", 35_010_000, 135_760_000, 11),
    ("札幌", 43_060_000, 141_350_000, 12),
    ("奈良", 34_680_000, 135_810_000, 11),
)
_AREAS = ("centre", "river", "slope")
_INTERVALS = (10, 10, 15, 15, 15, 20, 20, 20, 25, 30, 30, 45, 60)


def _position(area: str, rng: Random) -> _Position:
    if area == "centre":
        # 商业中心的地点更集中。
        return rng.randint(-500, 500) + rng.randint(-400, 400), rng.randint(-650, 650)
    if area == "river":
        return rng.choice((-1, 1)) * rng.randint(80, 590), rng.randint(-850, 850)
    # 山麓与高处各有一片设施，相邻景点也可能相隔很大的高度差。
    return rng.randint(-470, 470), rng.choice((-530, 530)) + rng.randint(-290, 290)


def _distance(p: _Position, q: _Position) -> int:
    # 可沿斜街走过共同的横纵距离，余下部分沿直街行走。
    x, y = abs(p[0] - q[0]), abs(p[1] - q[1])
    return max(x, y) + (41 * min(x, y) + 99) // 100


def _sample(group: str, seed: int) -> WalkCase:
    rng = Random(seed)
    city, lat, lon, scale = rng.choice(_CENTRES)
    area = rng.choice(_AREAS) if group == "corrupt_mixed" else group
    gaps = rng.choice(_INTERVALS), rng.choice(_INTERVALS)
    speed = rng.choice((52, 60, 68, 70, 75, 80, 86))
    bridges = -rng.randint(250, 790), rng.randint(250, 790)
    points: list[_Position] = []
    while len(points) < 4:
        p = _position(area, rng)
        if all(_distance(p, other) >= 40 for other in points):
            points.append(p)
    start, end, first, second = points

    def minutes(p: _Position, q: _Position) -> int:
        metres = _distance(p, q)
        if area == "river" and p[0] * q[0] < 0:
            metres = min(_distance(p, (0, y)) + _distance((0, y), q) for y in bridges)
        if area == "slope":
            # 上坡和下坡的体力开销不对称。
            metres += max(q[1] - p[1], 0) // 2 + max(p[1] - q[1], 0) // 8
        wait = rng.choice((0, 0, 1, 1, 2, 3, 5))
        return (metres + speed - 1) // speed + wait

    # 两个候选采用同一采样机制和相同通行规则，不按可达性重排或重新抽样。
    legs = tuple((minutes(start, stop), minutes(stop, end)) for stop in (first, second))
    fault = {0: "locked", 1: "closed", 2: "missing"}.get(rng.randrange(32), "")
    scene = Scenario(seed, city, gaps, legs, fault)
    # 压力组单条行程以 1/10 的假设概率错标一个入口。耗时仍取实际入口。
    if group == "corrupt_mixed" and rng.randrange(10) == 0:
        index = rng.randrange(4)
        x, y = points[index]
        points[index] = x + rng.choice((-1, 1)) * rng.randint(180, 640), y + rng.randint(-260, 260)

    def pin(p: _Position) -> tuple[float, float]:
        return (lat + p[1] * 9) / 1_000_000, (lon + p[0] * scale) / 1_000_000

    return WalkCase(scene, (pin(points[0]), pin(points[1]), pin(points[2]), pin(points[3])))


def validation() -> dict[str, tuple[WalkCase, ...]]:
    return {
        group: tuple(_sample(group, 317_000 + i * 1_000 + n) for n in range(320))
        for i, group in enumerate((*_AREAS, "corrupt_mixed"))
    }
