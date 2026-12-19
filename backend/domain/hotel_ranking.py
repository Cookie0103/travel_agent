"""按同一入住段的可核实属性给报价排序，价格使用每房晚日元。"""

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Literal

from backend.domain.geo import haversine_m
from backend.domain.travel_request import city_key

type Priority = Literal["price", "price_desc", "breakfast", "station", "rating", "rating_low"]

# 六个站点及来源也供离线世界生成器使用。
STATIONS = (
    ("京都", "京都站", 34.985556, 135.758611, "Q801046"),
    ("大阪", "大阪站", 34.702500, 135.496111, "Q801694"),
    ("奈良", "奈良站", 34.680661, 135.819022, "Q1150978"),
    ("東京", "东京站", 35.680833, 139.766944, "Q283196"),
    ("札幌", "札幌站", 43.068611, 141.350778, "Q801404"),
    ("福岡", "博多站", 33.589995, 130.420560, "Q137752767"),
)
_STATION_POINTS = {city: (lat, lon) for city, _, lat, lon, _ in STATIONS}
_PRIORITY_PATTERNS: tuple[tuple[Priority, re.Pattern[str]], ...] = (
    (
        "price",
        re.compile(
            r"最便宜|便宜.{0,5}(?:优先|排前|先)|(?:价格|价钱)(?:升序|从低到高|由低到高|优先)"
            r"|从便宜到贵|价格最低|按(?:价格|价钱)(?:排序|排)(?!序?(?:降序|[从由]高到低))"
        ),
    ),
    ("price_desc", re.compile(r"(?:价格|价钱)(?:排序)?(?:降序|[从由]高到低)|从贵到便宜|最贵优先")),
    ("rating_low", re.compile(r"评分(?:排序)?(?:[从由]低到高|升序)")),
    ("breakfast", re.compile(r"(?:含|带|有|要|提供)早[餐饭]|早[餐饭](?:优先|必须)")),
    (
        "station",
        re.compile(
            r"(?:离|距|到|靠近|邻近)?(?:车站|地铁站|火车站).{0,12}(?:近|以内|内|步行|走路)|(?:近站|靠近车站|靠近地铁站)"
        ),
    ),
    (
        "rating",
        re.compile(
            r"高评[分价]|评分(?!(?:排序)?[从由]低到高)"
            r".{0,5}(?:高|以上|优先|至少)|评分[从由]高到低"
        ),
    ),
)


_OTHER_OBJECT = re.compile(r"机票|航班|车票|门票|景点|餐厅|餐馆|寿司|租车")
_HOTEL_OBJECT = re.compile(r"酒店|旅馆|宾馆|住宿|房价|房型|民宿")
_RESET_SORT = re.compile(r"(?:恢复|改为|改回|按|用)默认(?:排序|顺序|推荐)?|取消排序|不排序")
_NEGATIVE = re.compile(
    r"不(?:用|要|必|在意|要求|需要|想|看|按)|无需|别(?=再|按|排|选|给|看|带|含|要|优先)|取消|无所谓|不关心"
)


def hotel_clauses(text: str) -> Iterable[str]:
    """切开同一轮里的改口与不同对象，避免把其他品类的要求带到住宿。"""
    for part in re.split(r"[。；！？;\n]", text):
        other = False
        for clause in re.split(r"[，,]|但(?:是)?|不过|改成|而是", part):
            if _HOTEL_OBJECT.search(clause):
                other = False
            elif _OTHER_OBJECT.search(clause):
                other = True
            if clause and not other:
                yield clause


def explicit_priority(texts: Iterable[str]) -> tuple[Priority, ...]:
    """按新到旧读取。清除一种旧偏好时仍保留其他维度。"""
    cancelled: set[Priority] = set()
    for text in texts:
        found: list[Priority] = []
        reset = False
        revoked: set[Priority] = set()
        for clause in hotel_clauses(text):
            if _RESET_SORT.search(clause):
                reset = True
                found.clear()
                continue
            hits = sorted(
                (m.start(), key)
                for key, pattern in _PRIORITY_PATTERNS
                if (m := pattern.search(clause))
            )
            if _NEGATIVE.search(clause):
                if hits or re.search(r"排|优先|升序|降序", clause):
                    if re.search("价格|价钱|贵|便宜", clause):
                        revoked.update(("price", "price_desc"))
                    if "评分" in clause:
                        revoked.update(("rating", "rating_low"))
                if re.search(r"早[餐饭]", clause):
                    revoked.add("breakfast")
                if re.search("车站|近站|地铁站", clause):
                    revoked.add("station")
                found = [k for k in found if k not in revoked]
                continue
            found.extend(key for _, key in hits if key not in found and key not in cancelled)
        cancelled.update(revoked)
        if found or reset:
            return tuple(found)
    return ()


def _number(value: object) -> float | None:
    if not isinstance(value, (float, int, Decimal, str)) or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def station_walk_minutes(card: Mapping[str, object]) -> float | None:
    stay = card.get("stay")
    city = stay.get("city") if isinstance(stay, dict) else None
    station = _STATION_POINTS.get(city_key(city)) if isinstance(city, str) else None
    lat, lon = _number(card.get("latitude")), _number(card.get("longitude"))
    if station is None or lat is None or lon is None:
        return None
    return haversine_m(lat, lon, *station) / 80


def nightly_jpy(card: Mapping[str, object]) -> float | None:
    stay, total = card.get("stay"), _number(card.get("total"))
    if not isinstance(stay, dict) or card.get("currency") != "JPY" or total is None:
        return None
    try:
        nights = (
            date.fromisoformat(stay["end_date"]) - date.fromisoformat(stay["start_date"])
        ).days
        rooms = stay["rooms"]
    except (KeyError, ValueError, TypeError):
        return None
    return total / (nights * rooms) if nights > 0 and isinstance(rooms, int) and rooms > 0 else None


def display_order(
    cards: Sequence[dict[str, object]],
    upper: float | None,
    priority: tuple[Priority, ...] = (),
    *,
    family: bool = False,
) -> list[dict[str, object]]:
    # 未知距离在默认排序取本组已知距离的中位数；明确要求近站时排在已知项之后。
    distances = [v for c in cards if (v := _number(c.get("station_walk_minutes"))) is not None]
    neutral_minutes = median(distances) if distances else 0.0
    budget = upper or 15_000

    def key(card: dict[str, object]) -> tuple[float, ...]:
        price = nightly_jpy(card)
        if price is None:
            return (2.0,)
        if upper is not None and price > upper:
            return (1.0, price - upper)
        rating = _number(card.get("review_average"))
        reviews = _number(card.get("review_count"))
        minutes = _number(card.get("station_walk_minutes"))
        breakfast = card.get("breakfast")
        breakfast_weight = (1.6 if family else 1) * 0.035
        attraction = math.fsum(
            (
                -0.35 * price / budget,
                0.17 * (rating if rating is not None else 3.5),
                0.025 * math.log(max(1.0, reviews or 0.0)),
                -0.02065 * (minutes if minutes is not None else neutral_minutes),
                breakfast_weight * (float(breakfast) if isinstance(breakfast, bool) else 0.5),
            )
        )
        order = {
            "price": price,
            "price_desc": -price,
            "rating_low": rating if rating is not None else math.inf,
            "rating": -rating if rating is not None else math.inf,
            "station": minutes if minutes is not None else math.inf,
            "breakfast": 0 if breakfast is True else (1 if breakfast is False else 2),
        }
        unsuitable = bool(card.get("qualification_unknown") or card.get("room_preference_mismatch"))
        return (0.0, float(unsuitable), *(order[p] for p in priority), -attraction)

    return sorted(cards, key=key)
