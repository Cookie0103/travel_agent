"""用题目动作和服务器地点事实独立复核局部改程，不读取模型提出的目标或题号。"""

import re
from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from typing import Literal
from uuid import UUID

from backend.domain.catalog import SIGHTSEEING_CATEGORIES, Place, inferred_indoor
from backend.domain.opening_hours import TOKYO
from backend.domain.plans import PlanItem
from backend.domain.travel_request import same_city, trip_segments
from eval.v3.cases import DraftDiffCheck, EditGoal
from eval.v3.facts import Snapshot

_DINING = {"restaurant", "food", "dining", "cafe", "ramen_restaurant"}


def scripted_goal(text: str) -> EditGoal | None:
    """兼容只标了日期和时段的旧题。新题可直接标注 goal，未知动作不得按换点算。"""
    # 类别应来自替换目标。已去过的场馆、否定句和“其他不要删”不能反过来决定动作。
    action = next(
        (
            match
            for match in re.finditer(
                r"减掉|删(?:掉|去|除)?|去掉|减少|少安排|移除|换|改成|改去|想吃|想去", text
            )
            if not re.search(
                "不要|不必|无需|别|不能|不想", text[max(0, match.start() - 3) : match.start()]
            )
        ),
        None,
    )
    if action is None:
        return None
    if action[0].startswith(("减", "删", "去掉", "少安排", "移除")):
        return "remove_sight" if re.search("景点|个点", text) else "remove_item"
    text = re.split(r"[，,。；;](?!比如|例如)", text[action.start() :], maxsplit=1)[0]
    if re.search(r"拉面|拉麵|ラーメン|ramen", text, re.IGNORECASE):
        return "ramen_dinner"
    if "室内" in text and "比如" in text:
        return "indoor_sight"
    if "歇歇" in text and "比如" in text:
        return "rest_stop"
    if re.search("公园或庭园|庭园或公园", text):
        return "park_or_garden"
    if "博物馆" in text or "博物館" in text:
        return "indoor_museum"
    if "水族馆" in text or "水族館" in text:
        return "aquarium"
    if re.search("换一个别的|换个景点|换一个景点|换个别的", text):
        return "replace_sight"
    return None


def claims_edit(answer: str) -> bool:
    """仅识别明确完工陈述，询问、计划和否定都不作为成功声明。"""
    for clause in re.findall(r"[^。？！?!，,；;\n]+[。？！?!，,；;\n]?", answer):
        if re.search(r"未|没|不|是否|可以|如果|建议|打算|[？?]", clause):
            continue
        if re.search(
            r"已(?:经)?[^。]{0,32}?(?:换|替换|删除|删去|减掉|去掉|少安排|改成|改为)", clause
        ):
            return True
    return False


def changed(
    items: tuple[PlanItem, ...], others: tuple[PlanItem, ...], places: Mapping[UUID, Place]
) -> list[PlanItem]:
    """同一家餐厅可有多次到访，一次匹配只抵消对应时刻的一项。"""

    def key(item: PlanItem) -> tuple[str, datetime]:
        return places[item.place_evidence_id].place_id, item.start

    remaining = Counter(map(key, others))
    delta = []
    for item in items:
        if remaining[key(item)]:
            remaining[key(item)] -= 1
        else:
            delta.append(item)
    return delta


def achieved(goal: EditGoal, old: Place | None, new: Place | None) -> bool:
    if goal == "remove_item":
        return old is not None and new is None
    if goal == "ramen_dinner":
        if old and old.category not in _DINING:
            return False
        return bool(
            new
            and new.category in _DINING
            and (
                new.category == "ramen_restaurant"
                or any(
                    re.search(r"拉面|拉麵|ラーメン|ramen", name, re.IGNORECASE)
                    for name in (new.name, *new.aliases)
                )
            )
        )
    if goal == "rest_stop":
        return bool(old and new and new.category in {"garden", "cafe", "coffee_shop"})
    if not old or old.category not in SIGHTSEEING_CATEGORIES:
        return False
    if goal == "remove_sight":
        return new is None
    if new is None or new.category not in SIGHTSEEING_CATEGORIES:
        return False
    if goal in {"indoor_museum", "indoor_sight"}:
        indoor = new.indoor if new.indoor is not None else inferred_indoor(new.category)
        return (goal == "indoor_sight" or new.category == "museum") and indoor is True
    if goal == "park_or_garden":
        return new.category in {"park", "garden"}
    if goal == "aquarium":
        return new.category == "aquarium"
    return True


def in_target(item: PlanItem, target: date, check: DraftDiffCheck) -> bool:
    start = item.start.astimezone(TOKYO)
    midpoint = start + (item.end.astimezone(TOKYO) - start) / 2
    part = "morning" if midpoint.hour < 12 else "afternoon" if midpoint.hour < 18 else "evening"
    return start.date() == target and part == check.part


def target_items(
    check: DraftDiffCheck,
    goal: EditGoal,
    target: date,
    items: tuple[PlanItem, ...],
    places: Mapping[UUID, Place],
) -> list[PlanItem]:
    # “减掉一个点”未授权代选。按可改项目数判歧义，途经车站不构成第二个景点。
    eligible = _DINING if goal == "ramen_dinner" else SIGHTSEEING_CATEGORIES
    if goal == "rest_stop":
        eligible = eligible | {"cafe", "coffee_shop"}
    return [
        i
        for i in items
        if in_target(i, target, check) and places[i.place_evidence_id].category in eligible
    ]


def edit_goal(
    check: DraftDiffCheck, text: str, baseline: Snapshot | None, final: Snapshot | None
) -> tuple[Literal["pass", "fail", "unknown"], str]:
    goal = check.goal or scripted_goal(text)
    if goal is None:
        return "unknown", "unlabeled_action"
    if not baseline or not baseline.draft or not final or not final.draft:
        return "unknown", "missing_draft"
    if baseline.request.start_date is None or not check.day:
        return "unknown", "missing_date"
    target = baseline.request.start_date + timedelta(days=check.day - 1)
    places = {**final.places, **baseline.places}
    before, after = baseline.draft.content.items, final.draft.content.items
    if any(i.place_evidence_id not in places for i in before) or any(
        i.place_evidence_id not in final.places for i in after
    ):
        return "unknown", "missing_place_evidence"
    old = {places[i.place_evidence_id].place_id for i in before}
    removed, added = changed(before, after, places), changed(after, before, places)
    if len(removed) > 1 or len(added) > 1 or (not removed and not added):
        return "fail", "wrong_edit_count"

    if check.edit_action and (not added or (check.edit_action == "replace") != bool(removed)):
        return "fail", "wrong_edit_action"
    if check.earliest_start and (
        not added
        or added[0].start.astimezone(TOKYO).time() < time.fromisoformat(check.earliest_start)
    ):
        return "fail", "before_requested_start"

    if any(not in_target(item, target, check) or item.locked for item in (*removed, *added)):
        return "fail", "wrong_target"
    candidates = len(target_items(check, goal, target, before, places))
    if candidates > 1:
        return "fail", "ambiguous_target"
    if removed and added and (removed[0].start, removed[0].end) != (added[0].start, added[0].end):
        return "fail", "target_time_changed"
    if goal == "ramen_dinner" and not removed and candidates:
        return "fail", "dinner_already_planned"
    prior = places[removed[0].place_evidence_id] if removed else None
    replacement = places[added[0].place_evidence_id] if added else None
    if not achieved(goal, prior, replacement):
        return "fail", "wrong_action_or_category"
    if replacement and replacement.place_id in old:
        return "fail", "already_used"
    if replacement:
        cities = [s.city for s in trip_segments(baseline.request) if s.arrive <= target <= s.depart]
        if not cities:
            return "unknown", "missing_city_or_date"
        if not any(same_city(c, replacement.city) for c in cities) or (
            prior and not same_city(prior.city, replacement.city)
        ):
            return "fail", "wrong_city"

    def kept(items: tuple[PlanItem, ...], delta: list[PlanItem]) -> list[tuple[object, ...]]:
        return [
            (
                places[i.place_evidence_id].place_id,
                i.start,
                i.end,
                i.locked,
                i.note,
                i.interest_citations,
                i.rain_alternative_place_evidence_id,
            )
            for i in items
            if i not in delta
        ]

    if kept(before, removed) != kept(after, added):
        return "fail", "other_items_changed"

    # 只复核本次变更重接的路段。替换或插入涉及入站和下一站，删除只涉及下一站。
    index = after.index(added[0]) if added else before.index(removed[0])
    for n in range(index, min(len(after), index + 1 + len(added))):
        current = after[n]
        ref = current.route_evidence_id
        if (
            n == 0
            or after[n - 1].end.astimezone(TOKYO).date() < current.start.astimezone(TOKYO).date()
        ):
            if ref is not None:
                return "fail", "unexpected_inbound_route"
            continue
        reports = [
            c
            for c in final.draft.validation.checks
            if c.subject == f"route:{n - 1}->{n}" and c.code.startswith("route_")
        ]
        if any(c.status == "conflict" for c in reports):
            return "fail", "adjacent_route_conflict"
        if (
            not ref
            or not reports
            or not all(
                c.code == "route_estimate" or (c.code == "route_live" and c.status == "verified")
                for c in reports
            )
        ):
            return "unknown", "missing_adjacent_route_evidence"
    return "pass", goal
