"""离线首次暂存。保留原时段，联合满足必去与整天缺站，最多核价一条新路段。"""

from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import combinations
from typing import Literal
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.commitments import names
from backend.domain.draft_feedback import minimum_place_gaps, sightseeing_ids
from backend.domain.evidence import EvidenceRecord
from backend.domain.geo import haversine_m
from backend.domain.itinerary import PLAN_ITEM_LIMIT, ItineraryProposal, ProposedItem, RouteEstimate
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.regional_rules import place_opening_state
from backend.domain.schedule_rules import (
    DEFAULT_SCHEDULE_LIMITS,
    condition_time,
    required_places,
    time_checks,
)
from backend.domain.travel_request import pace_constraint, same_city
from eval.evolve.draft_detour import BUFFER, _current
from eval.evolve.draft_recovery import Draft, Quote, Result, _check


@dataclass(frozen=True)
class Policy:
    enabled: bool = True
    objective: Literal["shortest", "margin", "finish"] = "shortest"
    skip_unpriced: frozenset[str] = frozenset()


OFF = Policy(enabled=False)
FIXED = Policy()
type Places = dict[UUID, Place]
type Items = tuple[ProposedItem, ...]


def _trusted_route(record: EvidenceRecord) -> bool:
    return (
        record.kind == "route"
        and record.provider == "synthetic"
        and record.source_ref == "synthetic:routes"
    )


def _supported_constraint(text: str) -> bool:
    """只接受能完整识别的硬条件。必去还须在 _places 中逐一匹配同城实体。"""
    if pace_constraint(text) or required_places(text):
        return True
    for role, prefix in (("arrival", "第一天抵达"), ("departure", "最后一天离开")):
        clock = condition_time(text, role)
        if clock is not None and text == f"{prefix}：{clock:%H:%M}":
            return True
    return False


def _places(draft: Draft) -> Places:
    """严格限制在同版开发记录。拒绝无法一一对应的门店、路段和别名。"""
    locations: Places = {}
    records = draft.records
    if len({r.evidence_id for r in records}) != len(records) or len(
        {(r.kind, r.entity_id) for r in records}
    ) != len(records):
        raise ValueError("重复证据或实体")
    for r in records:
        if not _current(draft, r):
            raise ValueError("过期或跨版本")
        if r.kind == "route":
            route = RouteEstimate.model_validate(r.value)
            if (
                not _trusted_route(r)
                or str(route.route_id) != r.entity_id
                or route.transport != draft.request.transport
            ):
                raise ValueError("路段错误")
            continue
        if r.kind != "place":
            raise ValueError("仅支持开发区无住宿草稿")
        p = Place.model_validate(r.value)
        if (
            r.entity_id != p.place_id
            or not draft.request.city
            or not same_city(draft.request.city, p.city)
            or p.source.provider != r.provider
            or p.source.data_mode != r.data_mode
            or p.source.source_ref != r.source_ref
            or p.source.content_version != r.content_version
            or p.source.retrieved_at > r.retrieved_at
        ):
            raise ValueError("地点来源错误")
        locations[r.evidence_id] = p
    for key in names(draft.request.hard_constraints):
        if (
            sum(
                key in {place_name_key(n) for n in (p.name, *p.aliases)} for p in locations.values()
            )
            != 1
        ):
            raise ValueError("必去地点不唯一或缺证")
    return locations


def _choose(
    draft: Draft, places: Places, policy: Policy
) -> tuple[Items, ProposedItem | None] | None:
    """仅取一个授权日的一站或两站。首选无新增路段，其次最短移动距离。"""
    req, base = draft.request, draft.proposal
    identities = sightseeing_ids(places)
    required = names(req.hard_constraints)
    labels = {k: {place_name_key(n) for n in (p.name, *p.aliases)} for k, p in places.items()}
    existing = {x.place_evidence_id for x in base.items}
    for ref in existing:
        required -= labels[ref]
    slots = []
    for x in dict.fromkeys(draft.slots):
        ref = x.place_evidence_id
        if ref in existing or ref not in identities or places[ref].reservation_required:
            continue
        if (
            x != ProposedItem(place_evidence_id=ref, start=x.start, end=x.end)
            or x.end <= x.start
            or x.start.astimezone(TOKYO).date() != x.end.astimezone(TOKYO).date()
            or place_opening_state(places[ref], x.start, x.end) != "open"
        ):
            continue
        slots.append(x)
    best = None
    rank = None
    for size in (1, 2):
        if len(base.items) + size > PLAN_ITEM_LIMIT:
            break
        for bundle in combinations(sorted(slots, key=lambda s: s.start), size):
            refs = {s.place_evidence_id for s in bundle}
            if len(refs) != size or not required <= set().union(*(labels[ref] for ref in refs)):
                continue
            day = bundle[0].start.astimezone(TOKYO).date()
            if (
                not req.start_date
                or not req.end_date
                or not req.start_date <= day <= req.end_date
                or bundle[-1].start.astimezone(TOKYO).date() != day
            ):
                continue
            prior = [x for x in base.items if x.start.astimezone(TOKYO).date() == day]
            if prior and size == 2:
                continue
            origin = (prior[-1] if prior else None) if size == 1 else bundle[0]
            if origin and origin.end + BUFFER >= bundle[-1].start:
                continue
            distance = 0.0
            if origin:
                a, b = places[origin.place_evidence_id], places[bundle[-1].place_evidence_id]
                distance = haversine_m(a.latitude, a.longitude, b.latitude, b.longitude)
            # 相同可选地点与时段。先保证不新增不必要的路线，再选一个完整组合。
            # 距离只用于选择，绝不能替代有向路线回执。
            cost = distance
            if policy.objective == "margin" and origin:
                cost = distance / 80 - (bundle[-1].start - origin.end).total_seconds() / 60
            if policy.objective == "finish":
                cost = bundle[-1].end.timestamp()
            key = (origin is not None, size, cost, distance)
            if rank is not None and key >= rank:
                continue
            items = tuple(sorted(base.items + bundle, key=lambda x: x.start))
            if minimum_place_gaps(req.start_date, req.end_date, items, identities):
                continue
            trial = base.model_copy(update={"items": items})
            if any(
                c.status != "verified" for c in time_checks(req, trial, DEFAULT_SCHEDULE_LIMITS)
            ):
                continue
            best, rank = (bundle, origin), key
    return best


def complete(draft: Draft, policy: Policy, *, quote: Quote) -> Result:
    req, base = draft.request, draft.proposal
    invalid = Result(base, (), ("unavailable",), 0, False)
    if (
        draft.phase != "initial"
        or draft.authorized is not True
        or req.segments
        or len(draft.slots) > PLAN_ITEM_LIMIT
        or any(
            x.start.astimezone(TOKYO).date() != x.end.astimezone(TOKYO).date() for x in base.items
        )
        or not req.start_date
        or not req.end_date
        or not req.transport
        or tuple(sorted(base.items, key=lambda x: x.start)) != base.items
    ):
        return invalid
    records = {r.evidence_id: r for r in draft.records}
    try:
        places = _places(draft)
        catalog = tuple((p.name, *p.aliases) for p in places.values())

        def check(p: ItineraryProposal, queries: int) -> Result:
            result = _check(draft, p, records, catalog, queries)
            gaps = set(result.gaps)
            if minimum_place_gaps(req.start_date, req.end_date, p.items, sightseeing_ids(places)):
                gaps.add("missing_stops")
            for c in result.checks:
                if c.status != "verified" and c.code in {
                    "visit_duration_range",
                    "daily_hours",
                    "daily_movement",
                    "child_day_limits",
                    "estimated_cost_over_budget",
                    "free_text_constraints",
                    "day_backtrack",
                    "pace_warning",
                }:
                    gaps.add(c.code)
            return replace(result, gaps=tuple(sorted(gaps)), accepted=not gaps)

        original = check(base, 0)
        if (
            not policy.enabled
            or original.accepted
            or req.soft_constraints
            or not all(_supported_constraint(c) for c in req.hard_constraints)
            or set(original.gaps) - {"missing_stops", "visit"}
        ):
            return original
        selected = _choose(draft, places, policy)
    except (ValueError, KeyError):
        return invalid
    if selected is None:
        return original
    bundle, origin = selected
    calls = 0
    try:
        if origin:
            if req.transport in policy.skip_unpriced:
                return original
            end = bundle[-1]
            calls = 1
            r = quote(origin.place_evidence_id, end.place_evidence_id, origin.end)
            if (
                not r
                or not _current(draft, r)
                or not _trusted_route(r)
                or r.evidence_id in records
                or any(x.entity_id == r.entity_id for x in draft.records)
            ):
                raise ValueError("无可用路段")
            route = RouteEstimate.model_validate(r.value)
            if (
                r.entity_id != str(route.route_id)
                or route.departure != origin.end
                or route.transport != req.transport
                or route.fare not in (None, 0)
                or not route.minutes
                or route.departure + timedelta(minutes=route.minutes) + BUFFER > end.start
                or route.from_place_id != places[origin.place_evidence_id].place_id
                or route.to_place_id != places[end.place_evidence_id].place_id
            ):
                raise ValueError("路段与候选不符")
            records[r.evidence_id] = r
            bundle = (*bundle[:-1], end.model_copy(update={"route_evidence_id": r.evidence_id}))
        items = tuple(sorted(base.items + bundle, key=lambda x: x.start))
        result = check(base.model_copy(update={"items": items}), calls)
    except (ValueError, KeyError):
        return replace(original, queries=calls)
    if result.accepted:
        return result
    return replace(
        original, queries=calls, gaps=tuple(sorted(set(original.gaps) | set(result.gaps)))
    )


def report() -> dict[str, object]:
    from eval.evolve.draft_examples import experiment

    return experiment()
