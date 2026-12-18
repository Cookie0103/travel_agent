"""跨城配对回放的公开合成输入与独立路线验收。"""

import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from itertools import batched
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, TypeAdapter

from backend.domain.catalog import Place
from backend.domain.execution import RuntimeEvent
from backend.domain.itinerary import RouteEstimate
from backend.domain.plans import PlanContent, PlanDraft
from backend.services.common import ServiceError
from backend.services.travel import TravelService
from eval.evolve.walk_workflow import FailedEdit
from eval.v3.cases import ROOT


class CityTrip(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    city: str
    first: str
    second: str
    goal: Literal["either", "only", "priority", "keep"]
    free: bool
    lat: float
    lng: float
    gaps: tuple[int, int]
    offset: float
    park: str = "樱桥公园"


def city_batch(repeat: int, *, transfer: bool = False) -> list[str]:
    arms, indices = ("EF", range(6, 9)) if transfer else ("AE", range(6))
    return [
        f"{arm}{n}{repeat}x" for n in indices for arm in (arms if (n + repeat) % 2 else arms[::-1])
    ]


def city_trip(spec: str) -> CityTrip:
    trips = TypeAdapter(list[CityTrip]).validate_json(
        (ROOT / "eval/cases/city-edits.json").read_bytes()
    )
    return trips[int(spec[1])]


def leg_fits(
    route: RouteEstimate, start_id: str, end_id: str, earliest: datetime, latest: datetime
) -> bool:
    return (
        route.transport == "walk"
        and route.from_place_id == start_id
        and route.to_place_id == end_id
        and route.minutes is not None
        and route.confidence == "estimate"
        and earliest <= route.departure
        and route.departure + timedelta(minutes=route.minutes) <= latest
    )


def leg_too_long(
    route: RouteEstimate, start_id: str, end_id: str, earliest: datetime, latest: datetime
) -> bool:
    return (
        route.from_place_id == start_id
        and route.to_place_id == end_id
        and route.transport == "walk"
        and route.confidence == "estimate"
        and route.departure == earliest
        and route.minutes is not None
        and route.minutes * 60 > (latest - earliest).total_seconds()
    )


def slot_check(
    answer: str, content: PlanContent, name: str, *, normalize_layout: bool = False
) -> tuple[str, FailedEdit]:
    """仅测合成三项草稿中间项目。地点和唯一完整时段须同句，歧义单列。"""
    if normalize_layout:
        # 诊断格式漏判，不能将相邻的任意两行合并。
        answer = answer.replace(content.items[1].start.date().isoformat() + " ", " ")
        answer = re.sub(
            r"(?m)^([ \t*-]*(?:景点|地点)\**[：:][^\n]+)\n(?=[ \t*-]*(?:起止时间|时间)\**[：:])",
            r"\1 ",
            answer,
        )
    matched = False
    for clause in re.split(r"(?<=[。！？!?；;])|\n", answer):
        line = re.sub(r"[\s*_]", "", clause).replace("十一点", "11点").replace("十点", "10点")
        line = re.sub(r"(\d{1,2})[点时](?:整|00分)?(?!\d)", r"\1:00", line)
        line = line.replace("：", ":")
        if name not in line or re.search(
            r"不确定|不能确定|可能|未确认是|没能|无法|不是|并非|不在|好像|待核|不清楚"
            r"|[？?]|吗|是否|不去|不安排|没有安排|没安排|或|备选|不再|并未|取消|改去",
            line,
        ):
            continue
        spans = re.findall(
            r"(?<!\d)(\d{1,2}:\d{2})(?:[-~～—–−至到]|→)+(?:上午)?(\d{1,2}:\d{2})(?!\d)", line
        )
        if normalize_layout:
            spans = list(dict.fromkeys(spans))
        if len(spans) != 1:
            continue
        for index, item in enumerate(content.items):
            if spans[0] != (
                item.start.strftime("%H:%M").lstrip("0"),
                item.end.strftime("%H:%M").lstrip("0"),
            ) and spans[0] != (item.start.strftime("%H:%M"), item.end.strftime("%H:%M")):
                continue
            if index != 1:
                return "misplaced", FailedEdit(False, ("wrong_place_slot",))
            matched = True
    return ("matched" if matched else "unresolved"), FailedEdit(matched, ())


async def route_audit(
    travel: TravelService,
    events: Sequence[RuntimeEvent],
    base: PlanDraft,
    current: PlanDraft,
    places: dict[UUID, Place],
    choices: tuple[UUID, UUID],
) -> dict[str, object]:
    """只使用本轮首次成功暂存之前的路线，保留原稿题检查是否确有时间冲突。"""
    refs: list[UUID] = []
    for e in events:
        if e.kind != "tool_finished" or e.code:
            continue
        if e.tool_name == "stage_plan_change":
            break
        if e.tool_name == "estimate_routes":
            refs.extend(UUID(k) for k in e.evidence_ids)
    routes = {}
    for group in batched(dict.fromkeys(refs), 50):
        try:
            resolved = await travel.resolve_evidence(events[0].context, group)
        except ServiceError:
            return {"routes_verified": False, "evidence_unavailable": True}
        for record in resolved:
            if (
                record.kind == "route"
                and record.status == "verified"
                and record.request_revision == base.request_revision
            ):
                routes[record.evidence_id] = RouteEstimate.model_validate(record.value)
    left, old, right = base.content.items
    origin = places[left.place_evidence_id].place_id
    end = places[right.place_evidence_id].place_id
    feasible = []
    late = False
    chosen = False
    for i, choice in enumerate(choices):
        point = places[choice].place_id
        directions = ((origin, point, left.end, old.start), (point, end, old.end, right.start))
        verified = [{key for key, v in routes.items() if leg_fits(v, *d)} for d in directions]
        if all(verified):
            feasible.append(i)
        if i == 0:
            late = any(
                not verified[j] and any(leg_too_long(v, *d) for v in routes.values())
                for j, d in enumerate(directions)
            )
        if len(current.content.items) == 3:
            _, b, c = current.content.items
            if b.place_evidence_id == choice:
                chosen = (
                    b.route_evidence_id in verified[0]
                    and c.route_evidence_id in verified[1]
                    and b.route_evidence_id != c.route_evidence_id
                )
    return {"routes_verified": chosen, "feasible": feasible, "first_too_far": late}
