"""离线初稿检查。将一个遗漏的必去点放进已授权的首尾空档，不编辑已暂存的草稿。"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from typing import Literal
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.commitments import names
from backend.domain.evidence import EvidenceRecord
from backend.domain.geo import haversine_m
from backend.domain.itinerary import (
    PLAN_ITEM_LIMIT,
    ItineraryProposal,
    ProposedItem,
    RouteEstimate,
    ValidationCheck,
)
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.regional_rules import place_opening_state
from backend.domain.schedule_rules import DEFAULT_SCHEDULE_LIMITS, time_checks
from backend.domain.travel_request import TravelRequest, same_city
from backend.domain.validation_levels import VALIDATION_LEVELS
from backend.domain.validator import validate_itinerary
from eval.evolve.request_delivery import draft_gaps
from eval.evolve.request_recovery import requires_confirmation

type Quote = Callable[[UUID, UUID, datetime], EvidenceRecord | None]


@dataclass(frozen=True)
class Draft:
    request: TravelRequest
    proposal: ItineraryProposal
    records: tuple[EvidenceRecord, ...]
    slots: tuple[ProposedItem, ...]
    now: datetime
    phase: Literal["initial", "staged", "saved"]
    authorized: bool = False


@dataclass(frozen=True)
class Strategy:
    order: Literal["off", "widest", "nearest", "pace", "margin", "grid"]
    metres_per_minute: int = 0
    reserve: int = 0


OFF = Strategy("off")
WIDEST = Strategy("widest")
DIRECT = Strategy("pace")


@dataclass(frozen=True)
class Result:
    proposal: ItineraryProposal
    checks: tuple[ValidationCheck, ...]
    gaps: tuple[str, ...]
    queries: int
    accepted: bool
    attempted: tuple[bool, ...] = ()  # True 查首项之前，False 查末项之后。


@dataclass(frozen=True)
class Edge:
    slot: ProposedItem
    first: bool
    origin: ProposedItem
    destination: ProposedItem
    metres: float
    grid_metres: float

    @property
    def minutes(self) -> float:
        return (self.destination.start - self.origin.end).total_seconds() / 60

    def priority(self, strategy: Strategy) -> float:
        if strategy.order == "widest":
            return self.minutes
        if strategy.order == "nearest":
            return -self.metres
        if strategy.order in {"pace", "grid"}:
            distance = self.grid_metres if strategy.order == "grid" else self.metres
            return -distance / max(1, self.minutes - strategy.reserve)
        return self.minutes * strategy.metres_per_minute - self.metres


def _check(
    draft: Draft,
    proposal: ItineraryProposal,
    records: dict[UUID, EvidenceRecord],
    catalog: tuple[tuple[str, ...], ...],
    queries: int,
) -> Result:
    route_ids = set()
    for item in proposal.items:
        if item.route_evidence_id is None:
            continue
        record = records[item.route_evidence_id]
        route = RouteEstimate.model_validate(record.value)
        if record.entity_id != str(route.route_id) or route.route_id in route_ids:
            raise ValueError("路线实体不一致或重复")
        route_ids.add(route.route_id)
    report = validate_itinerary(
        draft.request,
        proposal,
        tuple(records[k] for k in proposal.evidence_ids()),
        draft.now,
        place_catalog=catalog,
    )
    gaps = draft_gaps(draft.request, proposal.expected_revision, report.checks)
    for check in report.checks:
        if check.code == "must_visit":
            continue  # 已由 draft_gaps 逐个核对。
        if check.status == "conflict" or (
            check.status == "unknown"
            and (
                VALIDATION_LEVELS.get(check.code) == "block"
                or check.code.startswith("route_")
                and check.code != "route_estimate"
            )
        ):
            gaps.add(check.code)
    return Result(proposal, report.checks, tuple(sorted(gaps)), queries, not gaps)


def _edges(draft: Draft, places: dict[UUID, Place]) -> list[Edge]:
    req, proposal = draft.request, draft.proposal
    needed = names(req.hard_constraints)
    matches = [
        k
        for k, p in places.items()
        if needed.intersection(place_name_key(n) for n in (p.name, *p.aliases))
    ]
    if len(needed) != 1 or len(matches) != 1:
        return []
    target = matches[0]
    place = places[target]
    if not req.city or not same_city(req.city, place.city):
        return []
    edges = []
    for slot in dict.fromkeys(draft.slots):
        if (
            slot.place_evidence_id != target
            or slot.end <= slot.start
            or slot.route_evidence_id
            or slot.note
            or slot.interest_citations
            or slot.rain_alternative_place_evidence_id
        ):
            continue
        if any(t.astimezone(TOKYO).date() != req.start_date for t in (slot.start, slot.end)):
            continue
        if place_opening_state(place, slot.start, slot.end) != "open":
            continue
        first = slot.end < proposal.items[0].start
        if not first and slot.start <= proposal.items[-1].end:
            continue
        origin, destination = (slot, proposal.items[0]) if first else (proposal.items[-1], slot)
        items = (slot, *proposal.items) if first else (*proposal.items, slot)
        preview = proposal.model_copy(update={"items": items})
        if any(c.status != "verified" for c in time_checks(req, preview, DEFAULT_SCHEDULE_LIMITS)):
            continue
        a, b = places[origin.place_evidence_id], places[destination.place_evidence_id]
        edges.append(
            Edge(
                slot,
                first,
                origin,
                destination,
                haversine_m(a.latitude, a.longitude, b.latitude, b.longitude),
                # 只作街区排序启发式，随后仍由真实的路线接口契约提供用时。
                haversine_m(a.latitude, a.longitude, b.latitude, a.longitude)
                + haversine_m(b.latitude, a.longitude, b.latitude, b.longitude),
            )
        )
    return edges


type Evaluate = Callable[[Strategy, int], Result]


def prepare(draft: Draft, quote: Quote) -> Evaluate:
    """同一份只读初稿只校验一次。每个分支只缓存本次离线试验实际请求过的回执。"""
    req, proposal = draft.request, draft.proposal
    invalid = Result(proposal, (), ("unavailable",), 0, False)
    if (
        draft.phase != "initial"
        or draft.authorized is not True
        or not req.start_date
        or req.start_date != req.end_date
        or req.segments
        or req.transport != "walk"
        or len(proposal.items) >= PLAN_ITEM_LIMIT
        or any(requires_confirmation(c) for c in req.hard_constraints)
    ):
        return lambda *_: invalid
    evidence = {r.evidence_id: r for r in draft.records}
    if len(evidence) != len(draft.records):
        return lambda *_: invalid
    try:
        places = {
            key: Place.model_validate(r.value)
            for key, r in evidence.items()
            if r.kind == "place" and r.status == "verified" and r.applicable(req, draft.now)
        }
        if any(evidence[k].entity_id != p.place_id for k, p in places.items()):
            return lambda *_: invalid
        catalog = tuple((p.name, *p.aliases) for p in places.values())
        original = _check(draft, proposal, evidence, catalog, 0)
        if original.gaps != ("visit",):
            return lambda *_: original
        choices = _edges(draft, places)
    except (KeyError, ValueError):
        return lambda *_: invalid

    @cache
    def try_edge(edge: Edge) -> Result | None:
        src, dst = edge.origin, edge.destination
        receipt = quote(src.place_evidence_id, dst.place_evidence_id, src.end)
        if (
            not receipt
            or receipt.kind != "route"
            or receipt.status != "verified"
            or receipt.evidence_id in evidence
        ):
            return None
        try:
            route = RouteEstimate.model_validate(receipt.value)
            if (
                receipt.entity_id != str(route.route_id)
                or route.minutes is None
                or route.departure != src.end
                or route.minutes > edge.minutes
            ):
                return None
            linked = dst.model_copy(update={"route_evidence_id": receipt.evidence_id})
            items = (src, linked, *proposal.items[1:]) if edge.first else (*proposal.items, linked)
            trial = _check(
                draft,
                proposal.model_copy(update={"items": items}),
                evidence | {receipt.evidence_id: receipt},
                catalog,
                1,
            )
        except ValueError:
            return None
        return trial if trial.accepted else None

    def run(strategy: Strategy, budget: int) -> Result:
        if strategy.order == "off" or budget <= 0:
            return original
        attempted: list[bool] = []
        for edge in sorted(choices, key=lambda e: e.priority(strategy), reverse=True)[:budget]:
            attempted.append(edge.first)
            trial = try_edge(edge)
            if trial is not None:
                return replace(trial, queries=len(attempted), attempted=tuple(attempted))
        return replace(original, queries=len(attempted), attempted=tuple(attempted))

    return run


def recover(draft: Draft, quote: Quote, strategy: Strategy, *, budget: int = 1) -> Result:
    """校验原稿和修复稿。策略只决定查询次序，查询结果不能提前用于排序。"""
    return prepare(draft, quote)(strategy, budget)


def report() -> dict[str, object]:
    """与初稿恢复共用入口。仅评估离线开发夹具，不执行真实工具。"""
    from eval.evolve.draft_trials import experiment

    return experiment()
