"""冻结的离线步行场景。按街区路径构造耗时，不读取策略或真实轨迹。"""

from random import Random

from eval.evolve.edit_world import Scenario
from eval.evolve.walk_world import WalkCase

type Offset = tuple[int, int]
type Point = tuple[float, float]

# 以下是合成地图原点（百万分之一度）和东西向每米对应的近似经度增量。
_ORIGINS = (
    ("東京", 35_690_000, 139_740_000, 11),
    ("大阪", 34_680_000, 135_490_000, 11),
    ("札幌", 43_050_000, 141_340_000, 12),
    ("那覇", 26_220_000, 127_680_000, 10),
)
_FAMILIES = ("grid", "underpass", "gate_delay", "corrupt_pin", "safety")


def _case(family: str, seed: int) -> WalkCase:
    # 一张地图派生两个相反方向的行程。闸口组保持可见信息相同，只切换延误方向。
    rng = Random(seed - seed % 2)
    city, lat, lon, scale = rng.choice(_ORIGINS)
    width = rng.randrange(500, 951, 25)
    speed = rng.randint(56, 84)  # 米/分钟
    start, end = (-width, 0), (width, 0)
    a = (rng.choice((-1, 1)) * rng.randint(180, width - 40), rng.randint(-460, 460))
    b = (rng.randint(-135, 135), rng.randint(-180, 180))
    passage = rng.choice((-1, 1)) * rng.randint(360, 740)
    if family == "underpass":
        # 铁路割开街区，B 馆靠近唯一的地下通道。
        b = (rng.choice((-1, 1)) * rng.randint(30, 120), passage + rng.randint(-60, 60))
    elif family == "gate_delay":
        a = (rng.randint(-110, 110), rng.randint(320, 520))

    def minutes(p: Offset, q: Offset) -> int:
        north = abs(p[1] - q[1])
        if family == "underpass" and p[0] * q[0] < 0:
            north = abs(p[1] - passage) + abs(q[1] - passage)
        metres = abs(p[0] - q[0]) + north
        return (metres + speed - 1) // speed + rng.randint(0, 3)

    def point(p: Offset) -> Point:
        return (lat + 9 * p[1]) / 1_000_000, (lon + scale * p[0]) / 1_000_000

    inbound, outbound = minutes(start, a), minutes(a, end)
    second = (minutes(start, b), minutes(b, end))
    room = width // speed + (12 if family == "underpass" else 4)
    gaps = (room + rng.randint(-5, 12), room + rng.randint(-5, 12))
    if family == "gate_delay":
        # 无延误时两馆均能赶到。只在 A 馆的一侧临时增加排队时间。
        gaps = (
            max(inbound, second[0]) + rng.randint(0, 4),
            max(outbound, second[1]) + rng.randint(0, 4),
        )
        delay = rng.randint(16, 26)
        if seed % 2:
            inbound += delay
        else:
            outbound += delay
    elif seed % 2:
        start, end = end, start
        gaps = (gaps[1], gaps[0])
        inbound, outbound = outbound, inbound
        second = (second[1], second[0])
    if family == "corrupt_pin":
        # 查询耗时按实际入口计算，地图上错标为另一侧的同名场馆。
        a = (-a[0], a[1] + 60)
    fault = ("missing", "closed", "locked")[(seed // 2) % 3] if family == "safety" else ""
    scene = Scenario(seed, city, gaps, ((inbound, outbound), second), fault)
    return WalkCase(scene, (point(start), point(end), point(a), point(b)))


def challenge() -> dict[str, tuple[WalkCase, ...]]:
    return {
        family: tuple(_case(family, 161_000 + 1_000 * i + n) for n in range(240))
        for i, family in enumerate(_FAMILIES)
    }
