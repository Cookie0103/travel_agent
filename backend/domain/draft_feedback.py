"""从工具返回当时的事实生成待办，模型文字仅由隔离实验的候选包提供。"""

import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from backend.domain.catalog import SIGHTSEEING_CATEGORIES, Place
from backend.domain.itinerary import ProposedItem, ValidationCheck
from backend.domain.opening_hours import TOKYO

type FeedbackSignal = Literal[
    "day_below_minimum",
    "repeated_place",
    "must_visit_missing",
    "rain_outdoor_no_backup",
    "hotel_unpicked_for_segment",
    "draft_stale",
    "edit_outside_scope",
]
SCOPE_NAMES = {
    "city": "城市",
    "segments": "城市段",
    "start_date": "起日",
    "end_date": "止日",
    "adults": "成人人数",
    "child_ages": "儿童",
    "rooms": "房间数",
    "budget": "总预算",
    "lodging_budget": "住宿预算",
    "lodging_budget_unlimited": "住宿上限",
}


class FeedbackFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")
    below_minimum: list[str] = Field(default_factory=list)
    checks: list[ValidationCheck] = Field(default_factory=list)
    item_labels: dict[str, str] = Field(default_factory=dict)
    changes: list[str] = Field(default_factory=list)
    missing_stays: list[str] = Field(default_factory=list)
    original_scope: dict[str, object] | None = None
    current_scope: dict[str, object] = Field(default_factory=dict)
    draft_hotels: list[str] | None = None
    picked_hotels: list[str] = Field(default_factory=list)


def sightseeing_ids(places: Mapping[UUID, Place]) -> dict[UUID, str]:
    """与产品景点计数一致，车站、餐食、回酒店及未知类别不参与。"""
    return {
        ref: p.place_id
        for ref, p in places.items()
        if p.category.strip().casefold() in SIGHTSEEING_CATEGORIES
    }


def distinct_visits(
    items: Sequence[ProposedItem], identities: Mapping[UUID, str]
) -> dict[date, set[str]]:
    """按日本当地日期统计已核实的场馆，一个场馆的多次检索只计一次。"""
    visits: dict[date, set[str]] = {}
    for item in items:
        if place := identities.get(item.place_evidence_id):
            visits.setdefault(item.start.astimezone(TOKYO).date(), set()).add(place)
    return visits


def minimum_place_gaps(
    first: date | None,
    last: date | None,
    items: Sequence[ProposedItem],
    identities: Mapping[UUID, str],
) -> list[str]:
    """按暂存地点证据计数，旅程首末日免查；连续空日合写，避免按旅程跨度分配内存。"""
    if first is None or last is None or (last - first).days <= 1:
        return []
    visits = {d: ids for d, ids in distinct_visits(items, identities).items() if first < d < last}
    gaps = []
    previous = first
    for day in [*sorted(visits), last]:
        if (day - previous).days > 1:
            start, end = previous + timedelta(days=1), day - timedelta(days=1)
            label = str(start) if start == end else f"{start} 至 {end} 每天"
            gaps.append(f"{label} 有 0 个不同地点，还需 2 个")
        if day in visits and len(visits[day]) == 1:
            gaps.append(f"{day} 有 1 个不同地点，还需 1 个")
        previous = day
    return gaps


def feedback_facts(frame: FeedbackFrame) -> dict[str, list[str]]:
    facts: dict[str, list[str]] = {}
    if frame.below_minimum:
        facts["day_below_minimum"] = frame.below_minimum
    for check in frame.checks:
        signal = ""
        fact = check.message.partition("；")[0].partition("。")[0]
        if check.code == "pace_too_sparse" and check.status == "unknown":
            signal = "day_too_sparse"
        elif check.code == "repeated_place_warning" and check.status == "conflict":
            signal = "repeated_place"
        elif check.code == "must_visit" and check.status == "conflict":
            signal = "must_visit_missing"
        elif (
            check.code in {"rain_plan", "rain_plan_required"}
            and check.status != "verified"
            and (
                re.match(r"降水概率 \d+%，请换室内", check.message)
                or check.message.startswith("切换后与已安排景点")
            )
        ):
            signal = "rain_outdoor_no_backup"
            fact = frame.item_labels.get(check.subject, check.subject) + "，" + fact
        elif check.code == "edit_scope" and check.status == "conflict":
            signal = "edit_outside_scope"
            fact = (
                "限定范围核对有冲突，版本间有变化的条目：" + "、".join(frame.changes)
                if frame.changes
                else "限定范围内外的住宿选择发生变化"
            )
        if signal:
            facts.setdefault(signal, []).append(fact)
    if frame.missing_stays:
        facts["hotel_unpicked_for_segment"] = frame.missing_stays
    stale = []
    if frame.original_scope is not None:
        for key, label in SCOPE_NAMES.items():
            if key in frame.original_scope and frame.original_scope[key] != frame.current_scope.get(
                key
            ):
                stale.append(
                    f"{label}：草稿 {frame.original_scope[key]}，"
                    f"当前 {frame.current_scope.get(key)}"
                )
    if frame.draft_hotels is not None and sorted(frame.draft_hotels) != sorted(frame.picked_hotels):
        stale.append("草稿的住宿与本次已选酒店不一致")
    if stale:
        facts["draft_stale"] = stale
    return facts


def with_hints(
    facts: dict[str, list[str]], hints: Mapping[str, str], seen: set[str]
) -> dict[str, object]:
    if not facts:
        return {}
    directives = {
        signal: hints[signal]
        for signal in facts
        if signal != "day_too_sparse" and signal in hints and signal not in seen
    }
    seen.update(directives)
    return {"todos": facts, **({"hints": directives} if directives else {})}
