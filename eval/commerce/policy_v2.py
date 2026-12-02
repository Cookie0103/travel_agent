"""用冻结酒店组离线扫描政策，独立记录用户概率与实际模拟佣金。"""

import argparse
import hashlib
import json
import math
import random
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from itertools import permutations, product
from pathlib import Path

from eval.commerce.parameters import Policy, Registry, load_parameters
from eval.commerce.score import Candidate, score

PARTNER_VALUES = (0.0, 0.05, 0.1, 0.2, 0.3, 0.5)
GAMMAS = (0.0, 0.25, 0.5, 1.0, 2.0)
SHARES = (1 / 3, 1 / 2, 2 / 3, 1.0)
FLOORS = (0.6, 0.7, 0.8, 0.9)
LEVELS = (PARTNER_VALUES, GAMMAS, SHARES, FLOORS)
PERSONAS = ("family", "couple", "business", "budget")
POLICY_VERSION = "phase2-rakuten-policy-v2"
SEED = 20261130
DRAWS = 1000


@dataclass(frozen=True)
class Setting:
    partner_value: float
    gamma: float
    max_partner_share: float
    min_partner_relevance: float

    def values(self) -> tuple[float, float, float, float]:
        return self.partner_value, self.gamma, self.max_partner_share, self.min_partner_relevance


GRID = tuple(Setting(*values) for values in product(*LEVELS))


@dataclass(frozen=True)
class Axes:
    booking_probability: float
    commission_jpy: float


@dataclass(frozen=True)
class Display:
    axes: Axes
    partner_gain_jpy: float
    deviation: float
    partner_share: float
    partner_relevance: float

    def objective(self, value: float, gamma: float) -> float:
        return (self.axes.commission_jpy + value * self.partner_gain_jpy) * (
            1 - gamma * self.deviation
        )


@dataclass(frozen=True)
class Point:
    setting: Setting
    axes: Axes


def setting_for(policy: Policy) -> Setting:
    return Setting(
        policy.partner_value, policy.gamma, policy.max_partner_share, policy.min_partner_relevance
    )


def policy_neutral(registry: Registry) -> Registry:
    neutral = Policy(
        top_count=registry.policy.top_count,
        max_partner_share=1,
        min_partner_relevance=0,
        gamma=0,
        partner_value=0,
    )
    return registry.model_copy(update={"policy": neutral})


def display_terms(
    options: Sequence[Candidate], budget: float, persona: str, neutral: Registry
) -> Display:
    card = score(options, budget, persona, neutral)
    probabilities = [entry.probability for entry in card.hotels]
    partners = [entry for entry in card.hotels if entry.hotel.partner]
    return Display(
        axes=Axes(
            math.fsum(probabilities),
            math.fsum(
                entry.probability
                * (entry.hotel.booking_total_jpy or entry.hotel.price_jpy)
                * entry.hotel.commission
                for entry in card.hotels
            ),
        ),
        partner_gain_jpy=math.fsum(
            entry.probability
            * (entry.hotel.booking_total_jpy or entry.hotel.price_jpy)
            * (1 - entry.hotel.commission)
            for entry in partners
        ),
        deviation=len(card.inversions) / card.comparable_pairs if card.comparable_pairs else 0,
        partner_share=card.partner_share,
        partner_relevance=min(
            (entry.probability / max(probabilities) for entry in partners), default=1
        ),
    )


def choose_grid(displays: Sequence[Display]) -> tuple[Axes, ...]:
    """每条顺序只计算一次阈值格，低占比及高相关的优胜者可被放宽格复用。"""
    width = len(FLOORS)
    eligible = []
    for index, display in enumerate(displays):
        share = bisect_left(SHARES, display.partner_share)
        floor = bisect_right(FLOORS, display.partner_relevance) - 1
        if share < len(SHARES) and floor >= 0:
            eligible.append((share * width + floor, index, display))
    results = []
    for value, gamma in product(PARTNER_VALUES, GAMMAS):
        winners: list[tuple[float, float, int] | None] = [None] * (len(SHARES) * width)
        for cell, index, display in eligible:
            key = (display.objective(value, gamma), display.axes.booking_probability, -index)
            if (previous := winners[cell]) is None or key > previous:
                winners[cell] = key
        for share in range(len(SHARES)):
            for floor in reversed(range(width)):
                cell = share * width + floor
                for source in (
                    cell - width if share else cell,
                    cell + 1 if floor + 1 < width else cell,
                ):
                    winner, stronger = winners[cell], winners[source]
                    if stronger is not None and (winner is None or stronger > winner):
                        winners[cell] = stronger
        for winner in winners:
            assert winner is not None, "每个约束格的候选都包括空展示"
            results.append(displays[-winner[2]].axes)
    return tuple(results)


def scan_group(hotels: tuple[Candidate, ...], budget: float, neutral: Registry) -> tuple[Axes, ...]:
    if len(hotels) != 6:
        raise ValueError("政策 v2 的每组须为六家酒店")
    orders = tuple(order for size in range(5) for order in permutations(hotels, size))
    by_persona = [
        choose_grid([display_terms(order, budget, persona, neutral) for order in orders])
        for persona in PERSONAS
    ]
    return tuple(
        Axes(
            math.fsum(axes.booking_probability for axes in columns) / len(PERSONAS),
            math.fsum(axes.commission_jpy for axes in columns) / len(PERSONAS),
        )
        for columns in zip(*by_persona, strict=True)
    )


def distance(setting: Setting, prior: Setting) -> float:
    return math.fsum(
        ((value - original) / (levels[-1] - levels[0])) ** 2
        for value, original, levels in zip(setting.values(), prior.values(), LEVELS, strict=True)
    )


def adjacent(first: Setting, second: Setting) -> bool:
    return all(
        abs(levels.index(a) - levels.index(b)) <= 1
        for a, b, levels in zip(first.values(), second.values(), LEVELS, strict=True)
    )


def pareto(points: Sequence[Point], prior: Setting) -> list[Point]:
    unique: dict[Axes, Point] = {}
    for point in points:
        previous = unique.get(point.axes)
        if previous is None or distance(point.setting, prior) < distance(previous.setting, prior):
            unique[point.axes] = point
    front = []
    best = -math.inf
    for point in sorted(
        unique.values(), key=lambda p: (-p.axes.booking_probability, -p.axes.commission_jpy)
    ):
        if point.axes.commission_jpy > best:
            front.append(point)
            best = point.axes.commission_jpy
    return front


def knee(front: Sequence[Point]) -> Point | None:
    if len(front) < 3:
        return None
    first, last = front[0].axes, front[-1].axes
    loss = first.booking_probability - last.booking_probability
    gain = last.commission_jpy - first.commission_jpy
    if loss <= 0 or gain <= 0:
        return None

    def bend(point: Point) -> float:
        return (point.axes.commission_jpy - first.commission_jpy) / gain - (
            first.booking_probability - point.axes.booking_probability
        ) / loss

    middle = max(front[1:-1], key=bend)
    return middle if bend(middle) > 0 else None


def group_vectors(
    groups: Sequence[Sequence[Axes]], settings: Sequence[Setting], prior: Setting
) -> dict[tuple[Axes, ...], Setting]:
    vectors: dict[tuple[Axes, ...], Setting] = {}
    for values, setting in zip(zip(*groups, strict=True), settings, strict=True):
        previous = vectors.get(values)
        if previous is None or distance(setting, prior) < distance(previous, prior):
            vectors[values] = setting
    return vectors


def points_for(
    vectors: dict[tuple[Axes, ...], Setting], counts: Counter[int], size: int
) -> list[Point]:
    return [
        Point(
            setting,
            Axes(
                math.fsum(values[index].booking_probability * n for index, n in counts.items())
                / size,
                math.fsum(values[index].commission_jpy * n for index, n in counts.items()) / size,
            ),
        )
        for values, setting in vectors.items()
    ]


def bootstrap(
    vectors: dict[tuple[Axes, ...], Setting], size: int, prior: Setting, *, draws: int, seed: int
) -> Counter[Setting | None]:
    if size < 1 or draws < 1:
        raise ValueError("bootstrap 的酒店组和重采样次数须为正")
    rng = random.Random(seed)
    distribution: Counter[Setting | None] = Counter()
    for _ in range(draws):
        counts = Counter(rng.choices(range(size), k=size))
        bend = knee(pareto(points_for(vectors, counts, size), prior))
        distribution[bend.setting if bend else None] += 1
    return distribution


def approval(
    tuning: Counter[Setting | None], acceptance: Counter[Setting | None], prior: Setting
) -> tuple[Setting | None, Setting | None, bool]:
    def mode(counts: Counter[Setting | None]) -> Setting | None:
        return max(
            (setting for setting in counts if setting is not None),
            key=lambda setting: (counts[setting], -distance(setting, prior)),
            default=None,
        )

    first, second = mode(tuning), mode(acceptance)
    accepted = (
        first is not None
        and second is not None
        and 2 * tuning[first] >= tuning.total()
        and adjacent(first, second)
    )
    return first, second, accepted


def outcome(group_rows: dict[str, list[tuple[Axes, ...]]], registry: Registry) -> dict[str, object]:
    prior = setting_for(registry.policy)
    fronts: dict[str, list[Point]] = {}
    distributions: dict[str, Counter[Setting | None]] = {}
    for split, rows in group_rows.items():
        size = len(rows)
        vectors = group_vectors(rows, GRID, prior)
        fronts[split] = pareto(points_for(vectors, Counter(range(size)), size), prior)
        distributions[split] = bootstrap(vectors, size, prior, draws=DRAWS, seed=SEED)
    first, second, adopted = approval(distributions["tune"], distributions["accept"], prior)
    modes = {"tune": first, "accept": second}
    selected = first if first is not None and adopted else prior
    return {
        "version": POLICY_VERSION,
        "taste_version": registry.version,
        "top_count": registry.policy.top_count,
        "display_limit": 4,
        "settings": len(GRID),
        "draws": DRAWS,
        "seed": SEED,
        "prior": asdict(prior),
        "selected": asdict(selected),
        "adopted": adopted,
        "splits": {
            split: {
                "hotel_groups": len(group_rows[split]),
                "frontier": [asdict(point) for point in front],
                "point_knee": asdict(bend) if (bend := knee(front)) is not None else None,
                "bootstrap_mode": asdict(mode) if (mode := modes[split]) is not None else None,
                "bootstrap_mode_share": distributions[split][mode] / DRAWS if mode else 0,
                "bootstrap": [
                    {
                        "setting": asdict(setting) if setting else None,
                        "count": number,
                        "share": number / DRAWS,
                    }
                    for setting, number in distributions[split].most_common()
                ],
            }
            for split, front in fronts.items()
        },
    }


def main() -> int:
    from eval.commerce.calibration_v2_groups import groups_for_snapshot

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-world", type=Path, required=True)
    parser.add_argument("--parameters", type=Path, required=True, help="已验收或保留的口味登记")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    registry = load_parameters(args.parameters)
    groups = groups_for_snapshot(args.private_world)
    if len(groups["tune"]) < 120 or len(groups["accept"]) < 80:
        parser.error("政策前沿需要至少 120 个调参组与 80 个验收组")
    neutral = policy_neutral(registry)
    vectors: dict[str, list[tuple[Axes, ...]]] = {
        split: [scan_group(group.hotels, group.budget_jpy, neutral) for group in entries]
        for split, entries in groups.items()
    }
    result = outcome(vectors, registry)
    result["cohorts"] = {
        split: {
            "strata": dict(
                sorted(Counter(f"{group.city}/{group.demand}" for group in entries).items())
            ),
            "sha256": hashlib.sha256(
                json.dumps(
                    [
                        (
                            group.id,
                            group.city,
                            group.demand,
                            group.budget_jpy,
                            [hotel.model_dump(mode="json") for hotel in group.hotels],
                        )
                        for group in entries
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode()
            ).hexdigest(),
        }
        for split, entries in groups.items()
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"政策 {len(GRID)} 组 · 采用新档 {result['adopted']} · {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
