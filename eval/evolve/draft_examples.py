"""开发区原有请求和六城供应商。注入一份只写了首日一站的草稿，非历史模型输出。"""

from collections import defaultdict
from datetime import datetime, time, timedelta
from math import ceil
from uuid import UUID

import httpx

from backend.adapters.evaluation_world import places, serve
from backend.adapters.google_maps import _GooglePlace, place_from_response
from backend.domain.catalog import SIGHTSEEING_CATEGORIES, Place
from backend.domain.evidence import EvidenceKind, EvidenceRecord, evidence_conditions
from backend.domain.itinerary import ItineraryProposal, ProposedItem, RouteEstimate
from backend.domain.opening_hours import TOKYO
from backend.domain.regional_rules import place_opening_state
from backend.domain.travel_request import TravelRequest, same_city
from eval.core.evaluation_world import phase2_world
from eval.evolve.draft_completion import FIXED, OFF, Policy, complete
from eval.evolve.draft_recovery import Draft, Result
from eval.evolve.draft_trials import Trial
from eval.evolve.visit_replay import DAY
from eval.v3.phase2_split import Split, frozen_cases

NOW = datetime.combine(DAY, time(9), TOKYO)


def catalog() -> dict[str, Place]:
    result: dict[str, Place] = {}
    for city in phase2_world().cities:
        for raw in places(city):
            place = place_from_response(
                _GooglePlace.model_validate(raw), city.city, data_mode="synthetic"
            )
            key = place.source.source_ref
            if key in result:
                raise ValueError("地点来源不唯一")
            # 生产适配器用实时时钟。开发夹具固定到题库时钟。
            source = place.source.model_copy(
                update={"retrieved_at": NOW, "content_version": NOW.isoformat()}
            )
            result[key] = place.model_copy(update={"source": source})
    return result


def _record(req: TravelRequest, key: UUID, value: Place | RouteEstimate) -> EvidenceRecord:
    location = isinstance(value, Place)
    kind: EvidenceKind = "place" if location else "route"
    return EvidenceRecord(
        evidence_id=key,
        entity_id=value.place_id if isinstance(value, Place) else str(value.route_id),
        field_path=kind,
        kind=kind,
        value=value.model_dump(mode="json"),
        request_revision=req.revision,
        conditions=evidence_conditions(req, kind),
        provider="synthetic",
        data_mode="synthetic",
        source_ref=value.source.source_ref if isinstance(value, Place) else "synthetic:routes",
        content_version=NOW.isoformat(),
        retrieved_at=NOW,
        valid_until=NOW + timedelta(minutes=15),
    )


def sample(req: TravelRequest, directory: dict[str, Place]) -> Trial | None:
    if (
        not req.city
        or req.segments
        or not req.transport
        or not req.start_date
        or not req.end_date
        or not 1 <= (req.end_date - req.start_date).days <= 3
    ):
        return None
    locations = {
        UUID(int=i): p
        for i, p in enumerate(directory.values(), 1)
        if same_city(req.city, p.city) and p.category in SIGHTSEEING_CATEGORIES
    }
    # 首站取已知营业且不需要预约的第一处，候选来自同城目录，不按目标或判分挑选。
    base = None
    slots = []
    for offset in range((req.end_date - req.start_date).days + 1):
        day = req.start_date + timedelta(days=offset)
        for hour in (10, 14):
            start = datetime.combine(day, time(hour), TOKYO)
            for ref, p in locations.items():
                slot = ProposedItem(
                    place_evidence_id=ref, start=start, end=start + timedelta(minutes=90)
                )
                if p.reservation_required or place_opening_state(p, start, slot.end) != "open":
                    continue
                if offset:
                    slots.append(slot)
                elif not base:
                    base = slot
    if not base:
        return None
    proposal = ItineraryProposal(expected_revision=req.revision, items=(base,))
    records = tuple(_record(req, ref, p) for ref, p in locations.items())
    draft = Draft(req, proposal, records, tuple(slots), NOW, phase="initial", authorized=True)
    world = phase2_world()
    mode = req.transport

    def quote(src: UUID, dst: UUID, at: datetime) -> EvidenceRecord | None:
        def endpoint(ref: UUID) -> dict[str, object]:
            p = locations[ref]
            return {"location": {"latLng": {"latitude": p.latitude, "longitude": p.longitude}}}

        # 仅把请求对象交给本机夹具。无 HTTP 客户端，不能回落到真实服务。
        response = serve(
            httpx.Request(
                "POST",
                "https://routes.googleapis.com/directions/v2:computeRoutes",
                json={
                    "origin": endpoint(src),
                    "destination": endpoint(dst),
                    "departureTime": at.isoformat(),
                    "travelMode": {"walk": "WALK", "transit": "TRANSIT", "taxi": "DRIVE"}[mode],
                },
            ),
            world,
        )
        if response is None or response.status_code != 200:
            return None
        seconds = int(response.json()["routes"][0]["duration"].removesuffix("s"))
        key = UUID(int=10000 + src.int * len(directory) + dst.int)
        route = RouteEstimate(
            route_id=key,
            from_place_id=locations[src].place_id,
            to_place_id=locations[dst].place_id,
            departure=at,
            transport=mode,
            minutes=ceil(seconds / 60),
            confidence="estimate",
        )
        return _record(req, key, route)

    return Trial(draft, quote)


def dataset(split: Split) -> tuple[dict[str, str], dict[str, Trial]]:
    directory = catalog()
    rows = {}
    sources = {}
    for case in frozen_cases(split):
        if not case.seed_id or case.case_id in sources:
            raise ValueError("开发任务缺少来源或重复")
        sources[case.case_id] = case.seed_id
        if case.setup and case.setup.request:
            trial = sample(TravelRequest.model_validate(case.setup.request.model_dump()), directory)
            if trial:
                rows[case.case_id] = trial
    return sources, rows


type Runs = dict[str, Result]


def _run(rows: dict[str, Trial], policy: Policy) -> Runs:
    return {k: complete(t.draft, policy, quote=t.quote) for k, t in rows.items()}


def _arm(runs: Runs) -> dict[str, object]:
    return dict(
        outcomes={t: r.accepted for t, r in runs.items()},
        passed=sum(r.accepted for r in runs.values()),
        queries=sum(r.queries for r in runs.values()),
        queried=sorted(t for t, r in runs.items() if r.queries),
        gaps={t: list(r.gaps) for t, r in runs.items()},
    )


def _success(runs: Runs) -> set[str]:
    return {t for t, r in runs.items() if r.accepted}


def fit(
    sources: dict[str, str], rows: dict[str, Trial], fixed: Runs
) -> tuple[Policy, dict[str, object]]:
    """按反思区的实际回执识别持续缺价的交通方式。先比较修复，再比较无效查询。"""
    queried = defaultdict(set)
    for k, r in fixed.items():
        mode = rows[k].draft.request.transport
        if r.queries and mode:
            queried[mode].add(k)
    skipped = frozenset(
        mode
        for mode, ids in queried.items()
        if len({sources[k] for k in ids}) >= 2 and all("route_fare" in fixed[k].gaps for k in ids)
    )
    best = FIXED
    best_score = (len(_success(fixed)), -sum(r.queries for r in fixed.values()))
    steps = []
    for skip in dict.fromkeys((frozenset[str](), skipped)):
        for p in (
            Policy(skip_unpriced=skip),
            Policy(objective="margin", skip_unpriced=skip),
            Policy(objective="finish", skip_unpriced=skip),
        ):
            runs = fixed if p == FIXED else _run(rows, p)
            gains = _success(runs) - _success(fixed)
            losses = _success(fixed) - _success(runs)
            calls = sum(r.queries for r in runs.values())
            score = (len(_success(runs)), -calls)
            if not losses and score > best_score:
                best, best_score = p, score
            steps.append(
                dict(
                    objective=p.objective,
                    skip=sorted(skip),
                    gained=sorted(gains),
                    lost=sorted(losses),
                    queries=calls,
                )
            )
    return best, dict(objective=best.objective, skip=sorted(best.skip_unpriced), attempts=steps)


def _split(
    sources: dict[str, str], rows: dict[str, Trial], fixed: Runs, policy: Policy
) -> dict[str, object]:
    off = _run(rows, OFF)
    # 六城服务只返回 duration，不给公交或出租车票价。等预算强对照可直接利用该契约。
    provider_fixed = _run(rows, Policy(skip_unpriced=frozenset({"transit", "taxi"})))
    learned = _run(rows, policy)
    return dict(
        sources=len(set(sources.values())),
        tasks=len(sources),
        source_by_task=sources,
        eligible=len(rows),
        eligible_sources=len({sources[k] for k in rows}),
        unavailable=sorted(sources.keys() - rows.keys()),
        quotas=dict(max_stops=2, max_quotes=1),
        by_mode={k: t.draft.request.transport for k, t in rows.items()},
        arms=dict(
            off=_arm(off),
            fixed=_arm(fixed),
            provider_fixed=_arm(provider_fixed),
            learned=_arm(learned),
        ),
        gained=sorted(_success(learned) - _success(provider_fixed)),
        lost=sorted(_success(provider_fixed) - _success(learned)),
    )


def experiment() -> dict[str, object]:
    sources, rows = dataset("reflection")
    fixed = _run(rows, FIXED)
    learned, search = fit(sources, rows, fixed)
    reflection = _split(sources, rows, fixed, learned)
    validation_sources, other = dataset("validation")
    if set(sources.values()) & set(validation_sources.values()):
        raise ValueError("反思与验证来源交叉")
    validation = _split(validation_sources, other, _run(other, FIXED), learned)
    return dict(
        scope="development_draft_completion",
        search=search,
        reflection=reflection,
        validation=validation,
        # 每道题只有一个注入状态，永远不能因此触发付费或报告三次稳定。
        decision="stop",
    )
