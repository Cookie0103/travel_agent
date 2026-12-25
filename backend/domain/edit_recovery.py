"""单项替换失败后的有限动作。策略只能看到可靠时段和已查询的路线，不能写库。"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.domain.catalog import Place
from backend.domain.draft_edits import _slots, edit_goal
from backend.domain.itinerary import RouteLeg
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.plans import DraftEditStage, PlanContent, PlanItem, UpdateItem
from backend.domain.regional_rules import place_opening_state
from backend.domain.travel_request import TravelRequest

type Condition = Literal[
    "drift", "cached", "need", "need_in", "need_out", "tight_in", "tight_out", "late", "variable"
]
type Action = Literal["anchor", "reuse", "inbound", "outbound", "both", "stop"]
type Rule = tuple[Condition, Action]
type Lookup = Callable[[tuple[RouteLeg, ...]], Awaitable[tuple[UUID | None, ...]]]


@dataclass(frozen=True)
class State:
    drift: bool
    missing: tuple[bool, bool]
    available: tuple[bool, bool]
    gaps: tuple[int, int]
    late: bool = False
    variable: bool = True

    def signals(self) -> tuple[Condition, ...]:
        if self.drift:
            return ("drift",)
        tags: list[Condition] = ["late"] if self.late else []
        if self.variable:
            tags.append("variable")
        if any(self.missing):
            tags.append("need")
        if any(a and b for a, b in zip(self.missing, self.available, strict=True)):
            tags.append("cached")
        if self.missing[0]:
            tags.append("need_in")
        if self.missing[1]:
            tags.append("need_out")
        if all(self.missing):
            tags.append("tight_in" if self.gaps[0] <= self.gaps[1] else "tight_out")
        return tuple(tags)


class Program(BaseModel):
    """有序匹配。一次锚定、一次复用、每个方向至多一次查询。没有适用规则就退出。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    rules: tuple[Rule, ...] = Field(default=(), max_length=9)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({k for k, _ in self.rules}) != len(self.rules):
            raise ValueError("同一条件只能出现一次")
        return self

    def choose(self, state: State) -> Action:
        tags = state.signals()
        for condition, action in self.rules:
            if condition not in tags:
                continue
            if action == "stop":
                return action
            if state.drift:
                return action if action == "anchor" else "stop"
            if (
                action == "reuse"
                and "cached" in tags
                or action == "both"
                and "need" in tags
                or action == "inbound"
                and "need_in" in tags
                or action == "outbound"
                and "need_out" in tags
            ):
                return action
        return "stop"


@dataclass(frozen=True)
class Window:
    left: PlanItem
    target: PlanItem
    right: PlanItem
    change: DraftEditStage
    # 已与原时段、地点和交通方式匹配的证据。其他记录不得进入。
    bound: tuple[UUID | None, UUID | None]
    cached: tuple[UUID | None, UUID | None]
    late: bool = False
    variable: bool = True

    def legs(self) -> tuple[RouteLeg, RouteLeg]:
        op = self.change.operation
        assert isinstance(op, UpdateItem)
        point = op.item.place_evidence_id
        return (
            RouteLeg(
                from_evidence_id=self.left.place_evidence_id,
                to_evidence_id=point,
                departure=self.left.end,
            ),
            RouteLeg(
                from_evidence_id=point,
                to_evidence_id=self.right.place_evidence_id,
                departure=self.target.end,
            ),
        )


@dataclass(frozen=True)
class Result:
    patch: DraftEditStage | None
    steps: tuple[tuple[State, Action], ...]
    queries: int


async def recover(program: Program, window: Window, lookup: Lookup) -> Result:
    """不修改原稿和选址。只有两个有效证据都具备才返回待重新校验的候选。"""
    op = window.change.operation
    target = window.target
    if not isinstance(op, UpdateItem) or target.locked or target.item_id != op.item_id:
        return Result(None, (), 0)
    item = op.item
    drift = (item.start, item.end, item.note) != (target.start, target.end, target.note)
    gaps = (
        int((target.start - window.left.end).total_seconds() // 60),
        int((window.right.start - target.end).total_seconds() // 60),
    )
    if min(gaps) <= 0:
        return Result(None, (), 0)
    pairs = window.legs()
    bound = list(window.bound)
    steps: list[tuple[State, Action]] = []
    queries = 0
    for _ in range(4):
        if not drift and all(bound):
            break
        state = State(
            drift,
            (not bound[0], not bound[1]),
            (bool(window.cached[0]), bool(window.cached[1])),
            gaps,
            window.late,
            window.variable,
        )
        action = program.choose(state)
        steps.append((state, action))
        if action == "stop":
            return Result(None, tuple(steps), queries)
        if action == "anchor":
            item = item.model_copy(
                update={"start": target.start, "end": target.end, "note": target.note}
            )
            drift = False
        elif action == "reuse":
            bound = [key or cached for key, cached in zip(bound, window.cached, strict=True)]
        else:
            indices = [
                i
                for i in range(2)
                if not bound[i] and action in ("both", ("inbound", "outbound")[i])
            ]
            found = await lookup(tuple(pairs[i] for i in indices))
            queries += len(found)
            if len(found) != len(indices) or not all(found):
                return Result(None, tuple(steps), queries)
            for i, key in zip(indices, found, strict=True):
                bound[i] = key
    if drift or not all(bound) or bound[0] == bound[1]:
        return Result(None, tuple(steps), queries)
    fixed = window.change.model_copy(
        update={
            "operation": op.model_copy(
                update={"item": item.model_copy(update={"route_evidence_id": bound[0]})}
            ),
            "next_route_evidence_id": bound[1],
        }
    )
    return Result(fixed if fixed != window.change else None, tuple(steps), queries)


def eligible_window(
    text: str,
    request: TravelRequest,
    content: PlanContent,
    places: dict[UUID, Place],
    change: DraftEditStage,
) -> Window | None:
    """开发回放与工具相同的许可检查。仅处理明确换点、保留时间的陈述句。"""
    op = change.operation
    goal = edit_goal(text)
    if (
        not isinstance(op, UpdateItem)
        or not goal
        or goal.remove
        or goal.meal
        or request.revision != change.expected_revision
        or not _explicit_replacement(text)
    ):
        return None
    indices = _slots(goal, request, content.proposal(request.revision), places)
    if not indices or len(indices) != 1 or not 0 < indices[0] < len(content.items) - 1:
        return None
    i = indices[0]
    left, old, right = content.items[i - 1 : i + 2]
    place = places.get(op.item.place_evidence_id)
    # 只有原话点名且与补丁完全相同的地点才允许补路线。禁止改选或猜测。
    names = re.findall(r"(?:换成|改成|改为|换为)([^，。；！？,;!?]+)", text)
    if (
        not place
        or len(names) != 1
        or place_name_key(names[0]) != place_name_key(place.name)
        or place.place_id
        in {p.place_id for k, p in places.items() if k != op.item.place_evidence_id}
        or (op.item.note != old.note and not goal.keep_note)
        or old.locked
        or old.item_id != op.item_id
        or len({v.start.astimezone(TOKYO).date() for v in (left, old, right)}) != 1
        or place_opening_state(place, old.start, old.end) == "closed"
        or any(k not in places for k in (left.place_evidence_id, right.place_evidence_id))
        or old.proposed().model_copy(
            update={
                "place_evidence_id": op.item.place_evidence_id,
                "route_evidence_id": op.item.route_evidence_id,
                "start": op.item.start,
                "note": op.item.note,
                "end": op.item.end,
            }
        )
        != op.item
    ):
        return None
    return Window(left, old, right, change, (None, None), (None, None))


def _explicit_replacement(text: str) -> bool:
    """保守接纳单个直接指令。疑问、附加请求、撤回和待确认一律不重试。"""
    if re.search(
        r"[?？“”「」『』]|能否|是否|如果|假如|先别|暂不|只查|不要|不用|不许|无需|别改|别换|别动草稿|确认|等我|取消|删掉|可以吗",
        text,
    ):
        return False
    parts = [p.strip() for p in re.split("[。，；！,;!]", text) if p.strip()]
    if len(parts) > 1 and not re.match("(?:请)?(?:只|仅)?把第", parts[0]):
        if re.search(
            "改|换|查|假设|比如|举例|举个|示范|例子|允许|别|暂|预览|时段|草稿|计划|建议|考虑|原稿|假定|仅|能不能|可能|推迟|提前|还是",
            parts[0],
        ):
            return False
        parts = parts[1:]
    return bool(
        len(parts) >= 2
        and re.fullmatch(
            r"(?:请)?(?:只|仅)?把第[一二三四五六七八九十0-9]+天(?:上午|下午|晚上)(?:的)?景点(?:换成|改成|改为|换为)[^，。]{1,60}",
            parts[0],
        )
        and re.fullmatch(
            r"(?:请)?(?:沿用|保留|保持)(?:原来|原有|原|之前)?的?(?:起止)?(?:时刻|时间|时段)(?:(?:及|和|、)备注)?",
            parts[1],
        )
        and all(
            re.fullmatch(
                r"(?:其他|其余|别的)(?:都)?(?:不动|不变|别动)|只去这家|(?:步行)?赶不上就保留原稿",
                part,
            )
            for part in parts[2:]
        )
    )
