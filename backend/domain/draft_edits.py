"""由用户原话限定草稿改动。局部接口和整稿重写共用同一份终态检查。"""

import re
from dataclasses import dataclass
from uuid import UUID

from backend.domain.catalog import CATEGORIES, SIGHTSEEING_CATEGORIES, Place, inferred_indoor
from backend.domain.itinerary import ItineraryProposal, ProposedItem, ValidationCheck
from backend.domain.itinerary_revision import (
    _DATE,
    _KEEP_REST,
    _MEAL,
    _MEAL_WINDOWS,
    _ONLY_CHANGE,
    _scope_window,
    _slot,
    _within,
    limited_edit_target,
)
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.plans import PatchItemLocked, PlanContent, stays_of
from backend.domain.travel_request import TravelRequest

_DINING = {"restaurant", "cafe", "dining", "food", "ramen_restaurant"}


@dataclass(frozen=True)
class EditGoal:
    target: str
    remove: bool
    meal: str
    indoor: bool
    categories: frozenset[str]
    cafe: bool
    ramen: bool
    keep_note: bool
    exclusive_name: str


def edit_goal(text: str) -> EditGoal | None:
    target = limited_edit_target(text)
    if (
        not target
        or target in {"住宿", "酒店"}
        or "重排" in re.sub(r"(?:不要|不用|不必|别|禁止)(?:再)?重排", "", text)
    ):
        return None
    meal = _MEAL.search(target)
    # 单项动作才适用。纯时间调整、整日重排和更换酒店仍沿用原范围检查。
    if not meal and not re.search(r"上午|下午|晚上|景点|一个点", text):
        return None
    action = re.search(r"(?P<remove>删|减掉|去掉|移除|取消)|换|改成|改为|改去|想吃|想去|想改", text)
    if not action or re.search(r"(?:别|不想|不要|不用|不必)(?:再)?$", text[: action.start()]):
        return None
    remove = bool(action["remove"])
    # 仅从动作之后读目的地要求，原地点类别不能被误当成替代要求。
    goal = place_name_key(text[action.end() :])
    if not remove and re.match(r"(?:成|到|为)?(?:上午|下午|晚上|早上|中午|\d{1,2}[:点时])", goal):
        return None
    requirement = re.split("比如|例如|其他|其余|别的", goal, maxsplit=1)[0]
    categories = {c for name, values in CATEGORIES.items() if name in requirement for c in values}
    if "水族馆" in requirement:
        categories.add("aquarium")
    if "咖啡馆" in requirement:
        categories.update(("cafe", "coffee_shop"))
    exclusive = re.search(
        r"(?:换成|改成|改为|换为)([^，。；！？,;!?]{1,60})[，。；！？,;!?].{0,45}?(?:只去这家|仅限这家|只接受这家)",
        text,
    )
    return EditGoal(
        target,
        remove,
        meal[0] if meal else "",
        "室内" in requirement,
        frozenset(categories),
        "咖啡馆" in goal,
        bool(re.search("拉面|拉麵|ラーメン|ramen", requirement)),
        bool(
            re.search(
                r"(?:^|[。，,！；;])(?:请)?(?:(?:沿用|保留|保持)(?:原来|原有|原|之前)?的?(?:(?:起止)?(?:时间|时刻|时段)(?:和|及|、))?备注|备注(?:也)?(?:保留|不变|别动|照旧))",
                text,
            )
        ),
        place_name_key(exclusive[1]) if exclusive and not remove else "",
    )


def local_edit_only(text: str) -> bool:
    """用户只允许改某一项时，不得借全程条件更新使原稿失效。"""
    if not (_ONLY_CHANGE.search(text) or _KEEP_REST.search(text)):
        return False
    goal = edit_goal(text)
    return bool(
        goal
        and (
            goal.meal
            or _DATE.fullmatch(goal.target)
            or re.fullmatch(r"(?:上午|下午|晚上)(?:的)?(?:景点|安排|活动)?", goal.target)
        )
    )


def edit_items(
    goal: EditGoal, request: TravelRequest, content: PlanContent
) -> list[dict[str, object]]:
    """只向模型提供指定日期和相邻路线所需的锚点。不曝光第三方文本，不提前展示旧稿。"""
    day = goal.target.removesuffix(goal.meal)
    window = _scope_window(day, request) if day else None
    return [
        item.model_dump(
            mode="json", include={"item_id", "place_evidence_id", "start", "end", "locked"}
        )
        for item in content.items
        if window and item.start.astimezone(TOKYO).date() == window[0].date()
    ]


def _slots(
    goal: EditGoal, request: TravelRequest, proposal: ItineraryProposal, places: dict[UUID, Place]
) -> list[int] | None:
    day = goal.target.removesuffix(goal.meal) if goal.meal else goal.target
    window = _scope_window(day, request) if day else None
    if day and not window:
        return None
    indices = []
    for i, item in enumerate(proposal.items):
        if window and not _within(_slot(item, {}), window):
            continue
        if goal.meal:
            start, end = _MEAL_WINDOWS[goal.meal]
            midpoint = item.start + (item.end - item.start) / 2
            if not start <= midpoint.astimezone(TOKYO).hour < end:
                continue
        place = places.get(item.place_evidence_id)
        if place is None:
            return None
        if place.category in (_DINING if goal.meal else SIGHTSEEING_CATEGORIES) or (
            goal.cafe and place.category in {"cafe", "coffee_shop"}
        ):
            indices.append(i)
    return indices


def edit_anchor(
    goal: EditGoal, request: TravelRequest, content: PlanContent, places: dict[UUID, Place]
) -> dict[str, object]:
    """只发送已核实的匹配数和可用引用。未知、零项与多项严格分开。"""
    indices = _slots(goal, request, content.proposal(request.revision), places)
    if indices is None or len(indices) != 1:
        return {"matches": None if indices is None else len(indices)}
    i = indices[0]
    target = content.items[i]
    anchor: dict[str, object] = {"matches": 1, "locked": target.locked}
    if not target.locked:
        anchor["item_id"] = str(target.item_id)
        for label, j in (("previous", i - 1), ("next", i + 1)):
            if 0 <= j < len(content.items):
                other = content.items[j]
                if other.start.astimezone(TOKYO).date() == target.start.astimezone(TOKYO).date():
                    anchor[label] = str(other.place_evidence_id)
    return anchor


def _satisfies(goal: EditGoal, place: Place) -> bool:
    indoor = place.indoor if place.indoor is not None else inferred_indoor(place.category)
    if (
        goal.indoor
        and indoor is not True
        or goal.categories
        and place.category not in goal.categories
    ):
        return False
    if goal.ramen:
        return place.category == "ramen_restaurant" or (
            place.category in _DINING
            and any(
                re.search("拉面|拉麵|ラーメン|ramen", place_name_key(n))
                for n in (place.name, *place.aliases)
            )
        )
    return True


def _kept(old: tuple[ProposedItem, ...], new: tuple[ProposedItem, ...], successor: int) -> bool:
    if len(old) != len(new):
        return False
    for index, (before, after) in enumerate(zip(old, new, strict=True)):
        if index == successor:
            before = before.model_copy(update={"route_evidence_id": after.route_evidence_id})
        if before != after:
            return False
    return True


def check_edit_goal(
    goal: EditGoal,
    request: TravelRequest,
    before: ItineraryProposal,
    after: ItineraryProposal,
    places: dict[UUID, Place],
    checks: tuple[ValidationCheck, ...] = (),
) -> ValidationCheck:
    def reject(reason: str, message: str) -> ValidationCheck:
        return ValidationCheck(
            subject="revision", status="conflict", code="edit_scope", message=message
        ).tagged(f"draft_edit_goal:{reason}")

    old, new = _slots(goal, request, before, places), _slots(goal, request, after, places)
    if old is None or new is None:
        return reject("evidence", "无法核实指定时段或地点类别，请先核对日期和地点证据。")
    insert = bool(
        goal.meal
        and goal.meal != "那顿饭"
        and goal.meal != goal.target
        and not old
        and not goal.remove
    )
    if not insert and not old:
        return reject("absent", "原稿指定时段没有对应项目。请核对原时段，未经允许不要新增项目。")
    if len(old) > 1:
        return reject("ambiguous", f"指定时段有{len(old)}个匹配项，请先让用户明确要改的项目。")
    if len(new) != (0 if goal.remove else 1):
        return reject("action", "必须按要求删除或替换指定的一项，不能用其他动作代替。")
    if new:
        candidate = after.items[new[0]]
        place = places[candidate.place_evidence_id]
        if any(
            places.get(i.place_evidence_id)
            and places[i.place_evidence_id].place_id == place.place_id
            for i in before.items
        ):
            return reject("same_place", "请更换为不同地点，重新查询同一地点不能算替换。")
        if goal.exclusive_name and goal.exclusive_name not in {
            place_name_key(n) for n in (place.name, *place.aliases)
        }:
            return reject("destination", "用户指定了唯一地点，请核实名称，不要擅自换成同类地点。")
        if not _satisfies(goal, place):
            return reject("category", "新地点证据不满足指定的类别、室内属性或拉面要求，请换候选。")
        if old:
            original = before.items[old[0]]
            if old != new or (original.start, original.end) != (candidate.start, candidate.end):
                return reject("time", "请保留原位置与起止时刻，仅替换用户指定的地点。")
            if goal.keep_note and original.note != candidate.note:
                return reject("note", "用户要求保留原备注，请原样沿用。")
    left = tuple(v for i, v in enumerate(before.items) if i not in old)
    right = tuple(v for i, v in enumerate(after.items) if i not in new)
    index = (old or new)[0]
    if stays_of(before, request) != stays_of(after, request) or not _kept(left, right, index):
        return reject("outside", "未指定项目或住宿发生变化，请保留原稿，仅重算相邻路线。")
    affected = {f"route:{i - 1}->{i}" for i in range(index, index + 1 + len(new))}
    if any(
        c.subject in affected and c.code in {"route_missing", "route_duration", "route_source"}
        for c in checks
    ):
        return reject("routes", "缺少相邻路段的有效耗时，请按新顺序重新 estimate_routes。")
    action = "在空档补入餐厅" if insert else "删除一项" if goal.remove else "替换一项"
    return ValidationCheck(
        subject="revision",
        status="verified",
        code="edit_scope",
        message=f"已{action}，其余项目与住宿保留。相邻路线另行校验。",
    )


def restore_item_ids(before: PlanContent, after: PlanContent) -> PlanContent:
    """兼容整稿入口。仅在校验通过后按保留的时段继承原 ID 与锁。"""
    originals = {(i.start, i.end): i for i in before.items}
    items = []
    for incoming in after.items:
        original = originals.pop((incoming.start, incoming.end), None)
        if original:
            if original.locked and original.place_evidence_id != incoming.place_evidence_id:
                raise PatchItemLocked("不能修改用户锁定的行程项，请先由用户解锁")
            incoming = incoming.model_copy(
                update={"item_id": original.item_id, "locked": original.locked}
            )
        items.append(incoming)
    if any(i.locked for i in originals.values()):
        raise PatchItemLocked("不能删除用户锁定的行程项，请先由用户解锁")
    return after.model_copy(update={"items": tuple(items)})
