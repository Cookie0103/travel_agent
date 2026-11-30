"""固定六家酒店组，供口味校准和政策扫描共用。"""

import random
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

from data.eval_world.world import Commission, Demand, Hotel, Station, World, load_world
from eval.commerce.checks import Split, walking_minutes
from eval.commerce.score import Candidate

SEED = 20261130
GROUP_SIZE = 6
BUDGET_JPY = 15_000.0
DEMANDS: tuple[Demand, ...] = ("weekday", "weekend", "event")
SIZES: dict[Split, int] = {"tune": 120, "accept": 80}


@dataclass(frozen=True)
class HotelGroup:
    id: str
    city: str
    demand: Demand
    budget_jpy: float
    hotels: tuple[Candidate, ...]


def _quote(hotel: Hotel, station: Station, rate: Commission, demand: Demand) -> Candidate | None:
    price = hotel.prices_jpy[demand][0]
    if price is None:
        return None
    breakfast = hotel.breakfast_by_demand[demand][0] if hotel.breakfast_by_demand else None
    return Candidate(
        id=hotel.hotel_id,
        price_jpy=price,
        rating=hotel.rating,
        reviews=hotel.reviews,
        station_minutes=round(walking_minutes(hotel, station), 9),
        breakfast=hotel.breakfast if breakfast is None else breakfast,
        partner=rate.partner,
        commission=rate.basis_points / 10_000,
    )


def _partition(hotels: tuple[Hotel, ...], rng: random.Random) -> dict[Split, tuple[Hotel, ...]]:
    # 同一酒店的所有日期档只在同一个划分。先验固定约六四开，缺价不插补。
    count = round(len(hotels) * 0.6)
    for _ in range(4096):
        shuffled = rng.sample(hotels, len(hotels))
        left, right = shuffled[:count], shuffled[count:]
        if all(
            sum(hotel.prices_jpy[demand][0] is not None for hotel in part) >= GROUP_SIZE
            for part in (left, right)
            for demand in DEMANDS
        ):
            return {
                "tune": tuple(sorted(left, key=lambda item: item.hotel_id)),
                "accept": tuple(sorted(right, key=lambda item: item.hotel_id)),
            }
    raise ValueError("真实快照无法按固定种子划出各日期档都有足够报价的酒店集合")


def groups_for_world(
    world: World,
    rates: Mapping[str, Commission],
    *,
    seed: int = SEED,
) -> dict[Split, tuple[HotelGroup, ...]]:
    rng = random.Random(seed)
    pools: dict[Split, list[tuple[str, Demand, list[tuple[Candidate, ...]]]]] = {
        "tune": [],
        "accept": [],
    }
    for station in sorted(world.stations, key=lambda item: item.city):
        hotels = tuple(
            sorted(
                (hotel for hotel in world.hotels if hotel.city == station.city),
                key=lambda item: item.hotel_id,
            )
        )
        for split, part in _partition(hotels, rng).items():
            for demand in DEMANDS:
                quotes = tuple(
                    quote
                    for hotel in part
                    if (quote := _quote(hotel, station, rates[hotel.hotel_id], demand)) is not None
                )
                options = list(combinations(quotes, GROUP_SIZE))
                rng.shuffle(options)
                pools[split].append((station.city, demand, options))

    output: dict[Split, tuple[HotelGroup, ...]] = {}
    for split, pools_for_split in pools.items():
        groups: list[HotelGroup] = []
        queue = deque(pools_for_split)
        count = SIZES[split]
        while queue and len(groups) < count:
            city, demand, options = queue.popleft()
            quotes = options.pop()
            groups.append(
                HotelGroup(f"{split}-{len(groups) + 1:03d}", city, demand, BUDGET_JPY, quotes)
            )
            if options:
                queue.append((city, demand, options))
        if len(groups) != count:
            raise ValueError(f"划分 {split} 的互异六家酒店组只有 {len(groups)}，需要 {count}")
        output[split] = tuple(groups)
    return output


def groups_for_snapshot(path: Path) -> dict[Split, tuple[HotelGroup, ...]]:
    return groups_for_world(*load_world(path, source="rakuten"))
