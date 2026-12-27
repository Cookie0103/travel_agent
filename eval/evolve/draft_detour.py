"""首尾无法修复时，仅重算首次暂存前可更改的步行连接。"""

from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.commitments import names
from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import ProposedItem, RouteEstimate
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.regional_rules import place_opening_state
from backend.domain.travel_request import same_city
from eval.evolve.draft_recovery import OFF, Draft, Quote, Result, _check, recover

VISIT = timedelta(minutes=45)
BUFFER = timedelta(minutes=5)
EXTRA_WALK_MINUTES = 30


def _current(draft: Draft, record: EvidenceRecord) -> bool:
    # 试验只重算当前版本的合成路线。正常业务中 applicable 允许跨版本复用。
    return (
        record.data_mode == "synthetic"
        and record.field_path == record.kind
        and record.request_revision == draft.request.revision
        and record.status == "verified"
        and record.applicable(draft.request, draft.now)
    )


def _places(draft: Draft, target: UUID) -> dict[UUID, Place]:
    required = names(draft.request.hard_constraints)
    places: dict[UUID, Place] = {}
    matches = []
    for record in draft.records:
        if record.kind != "place":
            continue
        place = Place.model_validate(record.value)
        if (
            not _current(draft, record)
            or record.entity_id != place.place_id
            or place.source.data_mode != record.data_mode
            or place.source.provider != record.provider
            or place.source.source_ref != record.source_ref
            or place.source.content_version != record.content_version
            or not draft.request.city
            or not same_city(place.city, draft.request.city)
        ):
            raise ValueError("地点证据不可用")
        places[record.evidence_id] = place
        if required.intersection(place_name_key(n) for n in (place.name, *place.aliases)):
            matches.append(record.evidence_id)
    if (
        len(required) != 1
        or matches != [target]
        or len({p.place_id for p in places.values()}) != len(places)
        or places[target].reservation_required
        or any(
            slot.start.astimezone(TOKYO).date() != draft.request.start_date
            or slot.end.astimezone(TOKYO).date() != draft.request.end_date
            # 只调整无附加限制的备选时刻，不能丢掉备注、既定路线或引用。
            or slot
            != ProposedItem(place_evidence_id=target, start=slot.start, end=slot.start + VISIT)
            for slot in draft.slots
        )
    ):
        raise ValueError("仅允许补入一处明确、无需预约的必去地点")
    return places


def _register_walk(
    draft: Draft,
    records: dict[UUID, EvidenceRecord],
    origin: ProposedItem,
    destination: UUID,
    receipt: EvidenceRecord,
) -> int:
    if receipt.kind != "route" or not _current(draft, receipt):
        raise ValueError("缺少有效的步行回执")
    route = RouteEstimate.model_validate(receipt.value)
    if (
        receipt.entity_id != str(route.route_id)
        or route.transport != "walk"
        or route.fare != 0
        or not route.minutes
        or route.departure != origin.end
        or route.from_place_id != records[origin.place_evidence_id].entity_id
        or route.to_place_id != records[destination].entity_id
    ):
        raise ValueError("步行回执不符或费用未核实为零")
    # 即使直达路段不再出现在修复稿中，也不能冒用它的路线或证据编号。
    if receipt.evidence_id in records or any(
        r.kind == "route" and r.entity_id == receipt.entity_id for r in records.values()
    ):
        raise ValueError("路线或回执编号已占用")
    records[receipt.evidence_id] = receipt
    return route.minutes


def _admission(
    first: ProposedItem, last: ProposedItem, site: Place, minutes: int, adaptive: bool
) -> datetime | None:
    earliest = first.end + timedelta(minutes=minutes) + BUFFER
    latest = last.start - BUFFER - VISIT
    if not adaptive:
        half = (last.start - first.end - VISIT) // timedelta(minutes=2)
        middle = first.end + timedelta(minutes=half)
        if (
            earliest <= middle <= latest
            and place_opening_state(site, middle, middle + VISIT) == "open"
        ):
            return middle
        return None
    # 尚未取得离馆路线。优先选最早完整营业的时段，为下一程留下时间。
    start = earliest
    while start <= latest:
        state = place_opening_state(site, start, start + VISIT)
        if state == "open":
            return start
        if state == "unknown":
            return None
        start += timedelta(minutes=1)
    return None


def detour(
    draft: Draft,
    quote: Quote,
    *,
    allow_reroute: bool = False,
    route_locked: bool = False,
    adaptive: bool = True,
) -> Result:
    """调用方先试首尾两侧，失败后才尝试中途插入。查询数只含新增的两段。"""
    proposal = draft.proposal
    if allow_reroute is not True or route_locked is not False or len(proposal.items) != 2:
        return Result(proposal, (), ("unavailable",), 0, False)
    # 共享原初稿的授权、阶段、版本、用户改口和硬校验。OFF 不会查询首尾路线。
    original = recover(draft, quote, OFF)
    if original.gaps != ("visit",) or any(
        c.code == "free_text_constraints" for c in original.checks
    ):
        return original
    first, last = proposal.items
    if last.route_evidence_id is None or not draft.slots:
        return original
    records = {r.evidence_id: r for r in draft.records}
    ref = draft.slots[0].place_evidence_id
    queries = 0
    try:
        places = _places(draft, ref)
        catalog = tuple((place.name, *place.aliases) for place in places.values())
        old = records.pop(last.route_evidence_id)
        direct = _register_walk(draft, records, first, last.place_evidence_id, old)
        limit = direct + EXTRA_WALK_MINUTES
        if last.start - first.end <= VISIT + 2 * BUFFER:
            return original
        queries += 1
        incoming = quote(first.place_evidence_id, ref, first.end)
        if incoming is None:
            return replace(original, queries=queries)
        outbound = _register_walk(draft, records, first, ref, incoming)
        if outbound >= limit:
            return replace(original, queries=queries)
        start = _admission(first, last, places[ref], outbound, adaptive)
        if start is None:
            return replace(original, queries=queries)
        visit = ProposedItem(
            place_evidence_id=ref,
            start=start,
            end=start + VISIT,
            route_evidence_id=incoming.evidence_id,
        )
        queries += 1
        onward = quote(ref, last.place_evidence_id, visit.end)
        if onward is None:
            return replace(original, queries=queries)
        remaining = _register_walk(draft, records, visit, last.place_evidence_id, onward)
        if (
            remaining + outbound > limit
            or visit.end + timedelta(minutes=remaining) + BUFFER > last.start
        ):
            return replace(original, queries=queries)
        linked = last.model_copy(update={"route_evidence_id": onward.evidence_id})
        trial = proposal.model_copy(update={"items": (first, visit, linked)})
        result = _check(draft, trial, records, catalog, queries)
    except (KeyError, ValueError):
        return replace(original, queries=queries)
    return result if result.accepted else replace(original, queries=queries)
