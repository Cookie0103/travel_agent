"""实验策略。登记原话义务与核对真实地点是两步，不能把用户说过当作已经安排。"""

import re
import unicodedata
from datetime import date
from typing import Literal

from backend.domain.place_names import place_name_key
from backend.domain.room_choices import preserve_unmentioned_room_choices
from backend.domain.schedule_rules import required_places
from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)

type VisitStep = Literal["register", "preserve", "prioritize"]
APPROVED: tuple[VisitStep, ...] = ("register", "preserve", "prioritize")
_UNCERTAIN = re.compile(
    r"""[?"'“”‘’「」『』《》]|假如|如果|要是|除非|万一|或|二选|选一|其中|例如|比如|有空|有时间|赶得及|来得及"""
    r"|不登记|不记录|不记|别记|不要记|不锁|别锁|不要锁|撤销|算了|放弃|看情况|看时间|有条件|除外|条件允许|允许的话|来不及|时间够|时间紧|前提|若|否则|能去就去|可以不|看天气|取消|不再|撤回|改成|改为|不去|不想|别去|不用|不一定|未必|并非|不是|不要去|不必|别排|暂不|先别|先不"
    r"|上次|以前|下次|可选|备选地点|不确定|没决定|再考虑|随便|未定|以前|他说|标语|朋友的|计划书|曾经|往年|攻略|广告|导游|邮件|说|听|转发|引用|建议|推荐|问|朋友想|可能|也许|待定|还没决定"
)
_MARKER = r"(?:一定要去|必[须須]去|必去)"
_SUFFIX = re.compile(rf"(.+?)(?:是)?{_MARKER}")
_PREFIX = re.compile(rf"{_MARKER}:?(.+)")
_NAME = re.compile(
    r"[\u3400-\u9fffぁ-んァ-ン]{1,26}(?:公园|公園|动物园|動物園|水族馆|美术馆|美術館|博物馆|博物館|庭园|庭園|神社|寺|城|宫|宮|塔|馆|山|湖|岛|島)"
)
_INVALID = re.compile(
    r"^(?:要|去|我|再|先|住|到|看|逛|请|第|只|想|带|有|和|最|把|订|别|不|无|没|他|她|它|这|那|某|一|当天|全家|感觉|喜欢|希望|我们|还有|必须|是否|今|明|昨|除了|听说|大概|其他|最后|之类|不如|只有|想要|可能|曾经|一定|照顾|完全|不想)|酒店|车站|机场|餐厅|附近|其他|喜欢|然后|顺便|安排|还有|和|以及|跟|并且|与|再去|都得|同行|大家|中途|本次|这次|此次|第二|不是|不含|不要|孩子|同事|朋友|一家|别人"
)


def stated_visits(text: str) -> tuple[str, ...]:
    compact = "".join(unicodedata.normalize("NFKC", text).split())
    if _UNCERTAIN.search(compact) or len(re.findall(_MARKER, compact)) != 1:
        return ()
    for clause in re.split("[,;。!]", compact):
        if match := _PREFIX.fullmatch(clause) or _SUFFIX.fullmatch(clause):
            values = match[1].split("、")
            if len(values) <= 3 and all(
                _NAME.fullmatch(v) and not _INVALID.search(v) for v in values
            ):
                return tuple(dict.fromkeys(values))
    return ()


def names(conditions: tuple[str, ...]) -> set[str]:
    return {place_name_key(n) for v in conditions for n in required_places(v)}


def register(
    patch: ConversationRequestPatch, text: str, current: TravelRequest, today: date
) -> tuple[ConversationRequestPatch, tuple[str, ...]]:
    stated = stated_visits(text)
    key = "hard_constraints"
    if (
        not stated
        or patch.remove_hard_constraints
        or key in patch.clear
        or not patch.set_fields.model_fields_set
    ):
        return patch, ()
    incoming = patch.set_fields.hard_constraints
    present = preserve_unmentioned_room_choices(current.hard_constraints, incoming)
    known = names(present)
    added = tuple(n for n in stated if place_name_key(n) not in known)
    if not added or len(present) + len(added) > 20 or len(incoming) + len(added) > 20:
        return patch, ()
    labels = tuple(f"必去：{n}" for n in added)
    # 不扩大表单权限。只在没有其他新增硬条件时声明本轮明确说出的新值。
    explicit = patch.explicit_fields
    if (
        key not in explicit
        and not set(incoming) - set(current.hard_constraints)
        and len(explicit) < 15
    ):
        explicit = (*explicit, key)
    fields = patch.set_fields.model_copy(update={key: (*incoming, *labels)})
    alternative = patch.model_copy(update={"set_fields": fields, "explicit_fields": explicit})

    def preview(p: ConversationRequestPatch) -> TravelRequest:
        merged = preserve_unmentioned_room_choices(
            current.hard_constraints, p.set_fields.hard_constraints
        )
        updated = p.set_fields.model_copy(update={key: merged})
        return apply_request_patch(current, p.model_copy(update={"set_fields": updated}), today)[0]

    try:
        before = preview(patch)
        after = preview(alternative)
    except ValueError:
        return patch, ()
    if (
        before.revision != after.revision
        or before.model_dump(exclude={key}) != after.model_dump(exclude={key})
        or set(after.hard_constraints) != set(before.hard_constraints) | set(labels)
    ):
        return patch, ()
    return alternative, labels


def prioritize(
    rows: list[dict[str, object]], conditions: tuple[str, ...]
) -> list[dict[str, object]]:
    """仅调整本批可用地点的次序，两个不同地点共用别名时保留原顺序。"""
    required = names(conditions)
    if not required:
        return rows
    indexes: set[int] = set()
    for target in required:
        hits = []
        for i, row in enumerate(rows):
            aliases = row.get("aliases")
            labels = [row.get("name"), *(aliases if isinstance(aliases, (list, tuple)) else ())]
            if any(isinstance(v, str) and place_name_key(v) == target for v in labels):
                hits.append(i)
        if len(hits) == 1:
            indexes.add(hits[0])
    return [rows[i] for i in sorted(range(len(rows)), key=lambda i: i not in indexes)]
