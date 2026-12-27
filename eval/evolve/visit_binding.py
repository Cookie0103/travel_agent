"""把同轮必去条件绑定到一趟行程。只核对上下文，不借此写入日期、同行或价格。"""

import re
from datetime import date, timedelta

from backend.domain.commitments import stated_visits
from backend.domain.place_names import place_name_key
from backend.domain.travel_request import TravelRequest, city_key
from backend.domain.visit_clause import _VETO
from backend.tools.grounding import (
    _CALENDAR,
    _TRANSPORT,
    _calendar_days,
    _compact,
    _integer,
    _pace_clause,
)
from backend.tools.party_clause import _CITY, _NUM, _PLAN
from eval.evolve.visit_replay import DAY
from eval.evolve.visit_revision import _place_cities

# @ 代表一次完整日历表达，# 代表已与目录核对的城市。拒绝原文中的占位符。
# 每个片段必须完整匹配。用户的限制、引用和未识别的从句不能从原话中删除。
_TRIP = re.compile(
    rf"(?:我|我们)?(?:去|到|来|住)?#?(?:@(?:开始|起|入住|出发)?)?(?:去|到|住)?#?"
    rf"(?:玩|住)?(?:(?P<days>{_NUM})天)?(?:(?P<nights>{_NUM})(?:晚|夜))?"
)
_PARTY = re.compile(
    rf"@?(?:就我|我们)?(?:(?P<adults>{_NUM})(?:个|位|名)?(?:成人|大人|成年人))?"
    rf"(?:(?:和|带|带着)?(?:一个|一名)?(?P<age>\d{{1,2}})岁的?(?:孩子|儿童|小孩))?"
    rf"(?:去#)?"
)
_ROOMS = re.compile(rf"({_NUM})间房?")
_TRANSIT = re.compile(
    rf"(?:乘坐|坐|乘)?({'|'.join(_TRANSPORT.values())})(?:来回|往返)?(?:为主|就行)?"
)
_STATION = re.compile(r"([01]?\d|2[0-3])点(抵达|到达|离开)#站")
_PRICE = re.compile(r"(?:每间)?每晚[1-9]\d{0,6}(?:日元|円)(?:以?内)?")
_WEATHER = re.compile(
    r"天气(?:好|不错)(?:的话)?(?:就)?(?:多走走|多走一点)"
    r"|(?:下雨|雨天|天气不好|天气不行)(?:的话)?(?:请|就)?(?:给|安排)(?:个)?(?:室内)?备选"
)


def _calendar_agrees(
    current: TravelRequest, days: list[tuple[int | None, int, int]], nights: int | None
) -> bool:
    if not days:
        if nights is not None and current.start_date and current.end_date:
            return (current.end_date - current.start_date).days == nights
        return True
    try:
        start, *ends = [date(y or DAY.year, m, d) for y, m, d in days]
        end = start + timedelta(days=nights) if nights is not None else None
    except (ValueError, OverflowError):
        return False
    if start < DAY or current.start_date not in (None, start):
        return False
    if ends:
        if end not in (None, ends[0]) or ends[0] < start:
            return False
        end = ends[0]
    return current.end_date is None or (
        current.end_date >= start and (end is None or end == current.end_date)
    )


def _roles(parts: list[str], current: TravelRequest) -> frozenset[str]:
    """解释每个背景分句。缺值不填，已知值冲突、重复人数或多套日期一律拒绝。"""
    roles: set[str] = set()
    nights: int | None = None
    arrival = departure = None
    dates: list[tuple[int | None, int, int]] = []
    for part in parts:
        if m := _CALENDAR.search(part):
            if dates:
                return frozenset()
            dates = _calendar_days(m, DAY)
            part = part[: m.start()] + "@" + part[m.end() :]
            roles.add("dated")
        part = re.sub(_CITY, "#", part)
        if (m := _TRIP.fullmatch(part)) and (
            "#" in part or "@" in part or m["days"] or m["nights"]
        ):
            if not (m["days"] or m["nights"]):
                continue
            if nights is not None:
                return frozenset()
            days = _integer(m["days"]) if m["days"] else None
            nights = _integer(m["nights"]) if m["nights"] else (days or 0) - 1
            if nights is None or nights < 0 or days not in (None, nights + 1):
                return frozenset()
            roles.add("duration")
        elif (m := _PARTY.fullmatch(part)) and (m["adults"] or m["age"]):
            if m["adults"]:
                if "adults" in roles or _integer(m["adults"]) != current.adults:
                    return frozenset()
                roles.add("adults")
            if m["age"]:
                age = int(m["age"])
                if "child" in roles or age > 17 or current.child_ages not in (None, (age,)):
                    return frozenset()
                roles.add("child")
        elif m := _ROOMS.fullmatch(part):
            if "rooms" in roles or current.rooms not in (None, _integer(m[1])):
                return frozenset()
            roles.add("rooms")
        elif m := _STATION.fullmatch(part):
            if m[2] == "离开" and departure is None:
                departure = int(m[1])
            elif m[2] != "离开" and arrival is None:
                arrival = int(m[1])
            else:
                return frozenset()
        elif m := _TRANSIT.fullmatch(part):
            if "transport" in roles or (
                current.transport and not re.fullmatch(_TRANSPORT[current.transport], m[1])
            ):
                return frozenset()
            roles.add("transport")
        elif _PRICE.fullmatch(part):
            if (
                "price" in roles
                or current.budget
                or current.lodging_budget
                or current.lodging_budget_unlimited
            ):
                return frozenset()
            roles.add("price")
        elif _pace_clause(part):
            if "pace" in roles:
                return frozenset()
            roles.add("pace")
        elif not _PLAN.fullmatch(part.replace("当天行程", "行程")):
            return frozenset()
    if arrival is not None and departure is not None and arrival >= departure:
        return frozenset()
    if not _calendar_agrees(current, dates, nights):
        return frozenset()
    return frozenset(roles)


def contexts(text: str, current: TravelRequest) -> frozenset[str]:
    """完整原话须有单一目录实体。上下文角色只用于选择是否允许登记。"""
    compact = _compact(text)
    names = stated_visits(text)
    if (
        len(names) != 1
        or len(compact) > 280
        or re.search(r"\d\s+\d", text)
        or "@" in compact
        or "#" in compact
    ):
        return frozenset()
    cities = {city_key(c) for c in re.findall(_CITY, compact)}
    if current.city:
        cities.add(city_key(current.city))
    hits = [
        c for c in _place_cities().get(place_name_key(names[0]), ()) if not cities or c in cities
    ]
    if len(cities) > 1 or len(hits) != 1:
        return frozenset()
    parts = []
    named = False
    for part in re.split(r"[,。;!]", compact):
        # 只在已经明确点名后，允许另提完整的天气预案。不能反过来把有条件的
        # 景点、备选地点或尚待确认的安排当作必去。上方仍对整段原话执行 stated_visits。
        if not part or (named and _WEATHER.fullmatch(part)):
            continue
        if _VETO.search(part):
            return frozenset()
        if stated_visits(part) == names:
            named = True
        else:
            parts.append(part)
    return _roles(parts, current)
