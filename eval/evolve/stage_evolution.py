"""只在获准的首次暂存前，复用已有路线确定同日可行时段。离线，不读题号或终态。"""

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.choices import recognized_constraint_group
from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import (
    ItineraryProposal,
    ProposedItem,
    RouteEstimate,
    ValidationReport,
)
from backend.domain.opening_hours import TOKYO
from backend.domain.regional_rules import place_opening_state
from backend.domain.repair import DAY_END, DAY_START, at, conflicts, item_index
from backend.domain.schedule_rules import DEFAULT_SCHEDULE_LIMITS, day_items, time_checks
from eval.evolve.draft_completion import _trusted_route
from eval.evolve.request_delivery import draft_gaps
from eval.v3.stage_replay import CheckedStage, StageState

type Example = tuple[CheckedStage, tuple[EvidenceRecord, ...]]
type Record = dict[str, object]
type Issues = frozenset[str]

# 仅允许移动被校验点名的未锁定站点。方向、出发时刻、路线估时、时长均保持原值。
_ITEM = {"opening_hours", "departure_time", "route_departure", "route_gap", "overlap"}
_DAY = {"arrival_boundary", "departure_boundary"}
_FIXED = re.compile(r"预约|预订|锁定|不可|不改|不动|固定|准时|集合|赶车|航班|\d[:：点時时]")


@dataclass(frozen=True)
class Policy:
    triggers: Issues = frozenset()


OFF = Policy()


def _issues(report: ValidationReport) -> Issues:
    return frozenset(c.code for c in conflicts(report))


def _facts(state: StageState) -> tuple[dict[UUID, Place], dict[UUID, RouteEstimate]]:
    places: dict[UUID, Place] = {}
    routes: dict[UUID, RouteEstimate] = {}
    identities: set[str] = set()
    for source in state.records:
        if (
            source.data_mode != "synthetic"
            or source.status != "verified"
            or source.request_revision != state.request.revision
            or not source.applicable(state.request, state.observed)
        ):
            raise ValueError("只接受同一版本且有效的合成供给")
        if source.kind == "route":
            route = RouteEstimate.model_validate(source.value)
            if (
                not _trusted_route(source)
                or source.field_path != "route"
                or str(route.route_id) != source.entity_id
                or source.entity_id in identities
                or route.confidence != "estimate"
                or not route.minutes
            ):
                raise ValueError("路段不能核实")
            identities.add(source.entity_id)
            routes[source.evidence_id] = route
        elif source.kind == "place":
            place = Place.model_validate(source.value)
            if (
                source.field_path not in ("catalog", "place")
                or place.place_id != source.entity_id
                or place.source.provider != source.provider
                or place.source.data_mode != source.data_mode
                or place.source.source_ref != source.source_ref
                or place.source.content_version != source.content_version
                or place.source.retrieved_at > source.retrieved_at
            ):
                raise ValueError("地点与来源不符")
            places[source.evidence_id] = place
    return places, routes


def _affected(stage: CheckedStage, routes: dict[UUID, RouteEstimate]) -> set[int]:
    proposal = stage.state.proposal
    days = {f"day:{day.isoformat()}": indices for day, indices in day_items(proposal).items()}
    targets = set()
    for failure in conflicts(stage.report):
        if failure.code in _DAY:
            targets.add(days[failure.subject][0 if failure.code == "arrival_boundary" else -1])
        elif failure.code in _ITEM and (i := item_index(failure.subject)) is not None:
            if failure.code in {"route_departure", "overlap"} and i:
                # route_departure 既可能是车比上一站结束早，也可能比下一站开始晚。
                leg = proposal.items[i].route_evidence_id
                if leg and routes[leg].departure < proposal.items[i - 1].end:
                    targets.add(i - 1)
                    reach = routes[leg].departure + timedelta(minutes=routes[leg].minutes or 0)
                    if reach <= proposal.items[i].start:
                        continue
            targets.add(i)
        else:
            raise ValueError("有不能靠同日平移修复的冲突")
    return targets


def _slots(
    state: StageState, i: int, place: Place, routes: dict[UUID, RouteEstimate]
) -> ProposedItem | None:
    """固定真实出发时刻将各站分隔成独立窗口。找距原时间最近、停留全程营业的一分钟。"""
    items = state.proposal.items
    item = items[i]
    day = item.start.astimezone(TOKYO).date()
    duration = item.end - item.start
    if (
        place.reservation_required
        or _FIXED.search(item.note or "")
        or duration <= timedelta()
        or item.end.astimezone(TOKYO).date() != day
    ):
        return None
    req = state.conditions.defaults.schedule(state.request)
    lower, upper = at(day, DAY_START), at(day, DAY_END)
    if req.departure_time:
        lower = max(lower, at(day, req.departure_time))
    if i and items[i - 1].start.astimezone(TOKYO).date() == day:
        if not item.route_evidence_id:
            return None
        incoming = routes[item.route_evidence_id]
        if not incoming.minutes:
            return None
        lower = max(lower, incoming.departure + timedelta(minutes=incoming.minutes))
    if i + 1 < len(items) and items[i + 1].start.astimezone(TOKYO).date() == day:
        outgoing = items[i + 1].route_evidence_id
        if not outgoing:
            return None
        upper = min(upper, routes[outgoing].departure)
    latest = upper - duration
    if latest < lower:
        return None
    # 保留分钟精度和边界的秒数。只有本项可移动，不改报价、备注或前后站。
    possible = {
        lower + timedelta(minutes=m) for m in range((latest - lower) // timedelta(minutes=1) + 1)
    }
    possible.add(latest)
    for start in sorted(possible, key=lambda t: (abs(t - item.start), t)):
        if place_opening_state(place, start, start + duration) != "open":
            continue
        moved = item.model_copy(update={"start": start, "end": start + duration})
        one = state.proposal.model_copy(update={"items": (moved,)})
        if not any(c.status != "verified" for c in time_checks(req, one, DEFAULT_SCHEDULE_LIMITS)):
            return moved
    return None


def _protected(before: ValidationReport, after: ValidationReport) -> bool:
    if (
        after.status == "conflict"
        or after.known_cost != before.known_cost
        or after.estimated_cost != before.estimated_cost
    ):
        return False

    # 路段估时通过后仍然是估算。除了这项，不允许新增不确定项或损失验证证据。
    def checks(report: ValidationReport, status: str) -> Counter[tuple[str, str]]:
        return Counter(
            (c.subject, c.code)
            for c in report.checks
            if c.status == status and c.code != "route_estimate"
        )

    return checks(after, "unknown") <= checks(before, "unknown") and checks(
        before, "verified"
    ) <= checks(after, "verified")


def propose(
    stage: CheckedStage, extras: tuple[EvidenceRecord, ...] = (), policy: Policy = OFF
) -> ItineraryProposal:
    """调用方先核实允许平移且无历史草稿、无锁定。此轮不新增或替换任何证据。"""
    state = stage.state
    original = state.proposal
    problems = _issues(stage.report)
    if not problems or not problems <= policy.triggers:
        return original
    if (
        state.request.segments
        or any(c.code == "free_text_constraints" for c in stage.report.checks)
        or any(recognized_constraint_group(c) is None for c in state.request.soft_constraints)
        or not state.request.start_date
        or not state.request.end_date
    ):
        return original
    try:
        stage.verify()
        places, routes = _facts(state)
        targets = _affected(stage, routes)
        if any(
            c.code == "reservation_required" and item_index(c.subject) in targets
            for c in stage.report.checks
        ):
            return original
        items = list(original.items)
        for i in sorted(targets):
            slot = _slots(state, i, places[items[i].place_evidence_id], routes)
            if slot is None:
                return original
            items[i] = slot
        candidate = original.model_copy(update={"items": tuple(items)})
        result = replace(state, proposal=candidate).replay()
        if _protected(stage.report, result) and not draft_gaps(
            state.request, original.expected_revision, result.checks
        ):
            return candidate
    except (KeyError, ValueError, OverflowError):
        return original
    return original


def search(reflection: Sequence[Example]) -> tuple[Policy, list[Record]]:
    """从反思失败生成最小触发集合。按实际改变的样本去重，并回放整组原成功。"""
    for stage, _ in reflection:
        stage.verify()
    candidates = {_issues(s.report) for s, _ in reflection if s.report.status == "conflict"}
    policy = OFF
    history: list[Record] = []
    previous: set[int] = set()
    while True:
        best = None
        seen: set[tuple[int, ...]] = set()
        for causes in sorted(candidates, key=lambda c: (len(c), sorted(c))):
            if not causes or causes <= policy.triggers or not causes <= _DAY | _ITEM:
                continue
            child = Policy(policy.triggers | causes)
            gained, lost = [], []
            changed = set()
            for i, (stage, extra) in enumerate(reflection):
                proposed = propose(stage, extra, child)
                if proposed == stage.state.proposal:
                    continue
                changed.add(i)
                after = replace(stage.state, proposal=proposed).replay()
                if stage.report.status != "conflict" or not _protected(stage.report, after):
                    lost.append(i)
                elif i not in previous:
                    gained.append(i)
            key = tuple(sorted(changed))
            if key in seen:
                continue
            seen.add(key)
            record: Record = dict(
                parent=sorted(policy.triggers),
                action=sorted(causes - policy.triggers),
                gained=gained,
                lost=lost,
                kept=False,
            )
            history.append(record)
            if (
                gained
                and not lost
                and previous <= changed
                and (best is None or len(changed) > len(best[1]))
            ):
                best = (child, changed, record)
        if best is None:
            return policy, history
        policy, previous, selected = best
        selected["kept"] = True


def fit(reflection: Sequence[Example]) -> Policy:
    return search(reflection)[0]
