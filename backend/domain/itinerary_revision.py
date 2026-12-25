"""用前一版行程的已核实地点与时段检查用户明确限定的改动范围。"""

import re
from datetime import date, datetime, time, timedelta
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.itinerary import ItineraryProposal, ProposedItem, ValidationCheck
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.plans import stays_of
from backend.domain.travel_request import TravelRequest
from backend.domain.validation_levels import rule_status

_ONLY_CHANGE = re.compile(
    r"(?:只|仅)(?:想|需要)?(?:把|修改|调整|替换|改|换|删除|删)\s*"
    r"(.{1,80}?)(?:换成|改成|替换为|[，。,!！；;]|$)"
)
_PART = r"(上午|下午|晚上|全天)?(?:的?(?:安排|行程|活动))?"
_ORDINAL = re.compile(r"第(\d{1,2}|[一二三四五六七八九十])天" + _PART)
_MONTH_DAY = re.compile(r"(\d{1,2})月(\d{1,2})[日号]" + _PART)
_DAY_PARTS = {
    "上午": (timedelta(), timedelta(hours=12)),
    "下午": (timedelta(hours=12), timedelta(hours=18)),
    "晚上": (timedelta(hours=18), timedelta(days=1)),
}
_CHINESE_ORDINAL = dict(zip("一二三四五六七八九十", range(1, 11), strict=True))
_EDIT_TOLERANCE = timedelta(minutes=30)
type Slot = tuple[str, datetime, datetime]


_KEEP_REST = re.compile(
    r"(?:其他|其它|别的|其余|(?:上午|下午|晚上){1,2})(?:时间和安排)?(?:都|一律)?(?:照旧|不变|保持|不改|(?:不要|别|不)动)"
)
_DATE = re.compile(
    r"(?:第(?:\d{1,2}|[一二三四五六七八九十])天|\d{1,2}月\d{1,2}[日号])(?:上午|下午|晚上|全天)?"
)
_MEAL = re.compile(r"早[饭餐]|午[饭餐]|晚[饭餐]|那顿饭")
_MEAL_WINDOWS = {"早餐": (0, 11), "午餐": (11, 15), "晚餐": (17, 24), "那顿饭": (0, 24)}


def limited_edit_target(text: str) -> str | None:
    prefix = _ONLY_CHANGE.search(text)
    end = _KEEP_REST.search(text)
    clause = (prefix[1] if prefix else text[: end.start()] if end else "").strip()
    if not clause:
        dated = _DATE.search(text)
        if not (
            re.search(r"把(?:早[饭餐]|午[饭餐]|晚[饭餐]|那顿饭)(?:换成|改成|换一家)", text)
            or dated
            and re.search(r"换|删|减掉|去掉|移除|取消", text)
            and (re.search(r"上午|下午|晚上|景点", text) or _MEAL.search(text))
        ):
            return None
        clause = text
    if not prefix and not re.search(
        r"换|改|调整|想去|想吃|替换|重新排|删|减掉|去掉|移除|取消", clause
    ):
        return None
    dates = _DATE.findall(clause)
    if len(dates) > 1:
        return None
    day = dates[0] if dates else ""
    if meal := _MEAL.search(clause):
        return day + meal[0].replace("饭", "餐") if meal[0] != "那顿饭" else day + meal[0]
    if day:
        return day
    if not prefix and re.search(r"酒店|住宿", clause):
        return "酒店"
    return clause if prefix else None


_VISIT_PAIR = re.compile(
    r"(第(?:[1-9]\d?|[一二三四五六七八九十])天)(上午|下午|晚上)(?:、|和|及)?(上午|下午|晚上)各(?:安排|去|排)?[一1]个景点"
)


def paired_visits(text: str) -> tuple[str, str] | None:
    """精确双时段约束，不从一般偏好推断数量。"""
    if (match := _VISIT_PAIR.fullmatch(text)) and match[2] != match[3]:
        return match[1] + match[2], match[1] + match[3]
    return None


def _scope_window(target: str, request: TravelRequest) -> tuple[datetime, datetime] | None:
    if request.start_date is None or request.end_date is None:
        return None
    day = None
    part = None
    if ordinal := _ORDINAL.fullmatch(target):
        value, part = ordinal.groups()
        index = int(value) if value.isdecimal() else _CHINESE_ORDINAL[value]
        length = (request.end_date - request.start_date).days
        if 1 <= index <= length + 1:
            day = request.start_date + timedelta(days=index - 1)
    elif calendar := _MONTH_DAY.fullmatch(target):
        part = calendar[3]
        for year in {request.start_date.year, request.end_date.year}:
            try:
                candidate = date(year, int(calendar[1]), int(calendar[2]))
            except ValueError:
                continue
            if request.start_date <= candidate <= request.end_date:
                day = candidate
                break
    if day is None:
        return None
    midnight = datetime.combine(day, time.min, TOKYO)
    start, end = _DAY_PARTS.get(part or "", (timedelta(), timedelta(days=1)))
    return midnight + start, midnight + end


def _slot(item: ProposedItem, identities: dict[UUID, str]) -> Slot:
    return (
        identities.get(item.place_evidence_id, str(item.place_evidence_id)),
        item.start.astimezone(TOKYO),
        item.end.astimezone(TOKYO),
    )


def _day_part(value: datetime) -> tuple[date, int]:
    return value.date(), 0 if value.hour < 12 else 1 if value.hour < 18 else 2


def _within(slot: Slot, window: tuple[datetime, datetime]) -> bool:
    # 与评测一致：入住地开始日确定哪一天，条目中点确定上午、下午或晚上。
    start, end = window
    midpoint = slot[1] + (slot[2] - slot[1]) / 2
    wall = datetime.combine(slot[1].date(), midpoint.timetz())
    return start <= wall < end


def _same_slot(old: Slot, new: Slot) -> bool:
    old_id, old_start, old_end = old
    new_id, new_start, new_end = new
    unchanged = timedelta()
    return (
        old_id == new_id
        and old_start.date() == new_start.date()
        and _day_part(old_start + (old_end - old_start) / 2)
        == _day_part(new_start + (new_end - new_start) / 2)
        and unchanged <= new_start - old_start <= _EDIT_TOLERANCE
        and unchanged <= new_end - old_end <= _EDIT_TOLERANCE
    )


def _same_slots(old: list[Slot], new: list[Slot]) -> bool:
    return len(old) == len(new) and all(
        _same_slot(left, right) for left, right in zip(sorted(old), sorted(new), strict=True)
    )


def _kept_slots(old: list[Slot], new: list[Slot]) -> int:
    unmatched = sorted(new)
    kept = 0
    for prior in sorted(old):
        match = next(
            (i for i, candidate in enumerate(unmatched) if _same_slot(prior, candidate)), None
        )
        if match is not None:
            unmatched.pop(match)
            kept += 1
    return kept


def edit_scope_check(
    text: str,
    request: TravelRequest,
    before: ItineraryProposal,
    after: ItineraryProposal,
    places: dict[UUID, Place],
    *,
    historical_places: dict[UUID, str] | None = None,
    hotels: dict[UUID, tuple[str, str]] | None = None,
) -> ValidationCheck | None:
    target = limited_edit_target(text)
    if not target:
        return None
    place_ids = {
        **(historical_places or {}),
        **{ref: place.place_id for ref, place in places.items()},
    }
    old = [_slot(item, place_ids) for item in before.items]
    new = [_slot(item, place_ids) for item in after.items]
    identities = hotels or {}
    old_stays = {
        (stay.check_in, stay.check_out): identities.get(
            stay.hotel_evidence_id, stay.hotel_evidence_id
        )
        for stay in stays_of(before, request)
    }
    new_stays = {
        (stay.check_in, stay.check_out): identities.get(
            stay.hotel_evidence_id, stay.hotel_evidence_id
        )
        for stay in stays_of(after, request)
    }
    if target in {"酒店", "住宿"}:
        changes = sum(
            old_stays.get(k) != new_stays.get(k) for k in old_stays.keys() | new_stays.keys()
        )
        preserved = _same_slots(old, new) and changes <= 1
    elif meal := _MEAL.search(target):
        # 无日期的“那顿饭”只能从原草稿唯一定位；有多种指代时须追问。
        day = target[: meal.start()]
        window = _scope_window(day, request) if day else None
        meal_start, meal_end = _MEAL_WINDOWS[meal[0]]
        restaurant_ids = {
            p.place_id
            for p in places.values()
            if p.category in {"restaurant", "cafe", "food", "dining"}
        }

        def is_meal(slot: Slot) -> bool:
            mid = slot[1] + (slot[2] - slot[1]) / 2
            return (
                slot[0] in restaurant_ids
                and meal_start <= mid.hour < meal_end
                and (not day or window is not None and _within(slot, window))
            )

        if sum(is_meal(slot) for slot in old) != 1:
            return ValidationCheck(
                subject="revision",
                status="unknown",
                code="edit_scope",
                message="请确认要换哪一天、哪一顿饭。",
            )
        preserved = (
            old_stays == new_stays
            and sum(is_meal(slot) for slot in new) == 1
            and _same_slots(
                [slot for slot in old if not is_meal(slot)],
                [slot for slot in new if not is_meal(slot)],
            )
        )
    elif window := _scope_window(target, request):
        preserved = old_stays == new_stays and _same_slots(
            [slot for slot in old if not _within(slot, window)],
            [slot for slot in new if not _within(slot, window)],
        )
    else:
        matching_sites = {
            place.place_id
            for place in places.values()
            if place_name_key(target)
            in {place_name_key(name) for name in (place.name, *place.aliases)}
        }
        matches = [i for i, slot in enumerate(old) if slot[0] in matching_sites]
        if len(matches) != 1:
            return ValidationCheck(
                subject="revision",
                status="unknown",
                code="edit_scope",
                message="请确认只修改的日期、景点或住宿，才能逐项核对保留范围。",
            )
        index = matches[0]
        old_other = old[:index] + old[index + 1 :]
        new_other = new[:index] + new[index + 1 :] if len(new) == len(old) else new
        preserved = old_stays == new_stays and _same_slots(old_other, new_other)
    kept = _kept_slots(old, new)
    return ValidationCheck(
        subject="revision",
        status=rule_status("edit_scope", preserved),
        code="edit_scope",
        message=(
            f"前一版 {len(old)} 项中保留 {kept} 项，未点名的时段和住宿与限定范围一致。"
            if preserved
            else f"前一版 {len(old)} 项中保留 {kept} 项，请恢复用户未点名修改的时段及住宿。"
        ),
    )
