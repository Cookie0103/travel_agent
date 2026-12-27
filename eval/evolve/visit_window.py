"""两侧插入失败时，仅在显式授权内提前第二项活动，按新出发时间重查末段。"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from backend.domain.evidence import EvidenceRecord
from backend.domain.regional_rules import place_opening_state
from eval.evolve.draft_detour import BUFFER, _places, _register_walk
from eval.evolve.draft_recovery import DIRECT, Draft, Quote, Result, _check, recover


@dataclass(frozen=True)
class Window:
    """用户同意调整此未锁定初稿第二项的分钟上限。未获得同意时不构造。"""

    draft: Draft
    minutes: int


def extend(draft: Draft, quote: Quote, *, window: Window | None = None) -> tuple[Result, Result]:
    """同一份原结果分叉，只对已观察到的超时尝试一次调整。"""
    seen: dict[tuple[UUID, UUID, datetime], EvidenceRecord | None] = {}

    def observe(src: UUID, dst: UUID, when: datetime) -> EvidenceRecord | None:
        result = quote(src, dst, when)
        seen[src, dst, when] = result
        return result

    original = recover(draft, observe, DIRECT, budget=2)
    if (
        original.accepted
        or original.gaps != ("visit",)
        or set(original.attempted) != {True, False}
        or window is None
        or window.draft != draft
        or type(window.minutes) is not int
        or not 1 <= window.minutes <= 30
        or len(draft.proposal.items) != 2
        or len(draft.slots) != 2
        or any(c.code == "free_text_constraints" for c in original.checks)
    ):
        return original, original
    first, last = draft.proposal.items
    slots = [s for s in draft.slots if s.start >= last.end]
    if len(slots) != 1 or last.note or not last.route_evidence_id:
        return original, original
    slot = slots[0]
    target = slot.place_evidence_id
    receipt = seen.get((last.place_evidence_id, target, last.end))
    if not receipt:
        return original, original
    records = {r.evidence_id: r for r in draft.records}
    fallback = original
    try:
        places = _places(draft, target)
        site = places[last.place_evidence_id]
        old = records.pop(last.route_evidence_id)
        direct = _register_walk(draft, records, first, last.place_evidence_id, old)
        walk = _register_walk(draft, records, last, target, receipt)
        overrun = last.end + timedelta(minutes=walk) - slot.start
        shift = overrun + BUFFER
        if (
            site.reservation_required
            or overrun <= timedelta(0)
            or shift > timedelta(minutes=window.minutes)
        ):
            return original, original
        moved = last.model_copy(update=dict(start=last.start - shift, end=last.end - shift))
        if (
            first.end + timedelta(minutes=direct) + BUFFER > moved.start
            or place_opening_state(site, moved.start, moved.end) != "open"
        ):
            return original, original
        # 已消费的额外查询即使失败也入账。旧报价不能代替新出发时刻的回执。
        fallback = replace(original, queries=original.queries + 1)
        fresh = quote(moved.place_evidence_id, target, moved.end)
        if not fresh:
            return original, fallback
        duration = _register_walk(draft, records, moved, target, fresh)
        if moved.end + timedelta(minutes=duration) + BUFFER > slot.start:
            return original, fallback
        visit = slot.model_copy(update=dict(route_evidence_id=fresh.evidence_id))
        proposal = draft.proposal.model_copy(update=dict(items=(first, moved, visit)))
        catalog = tuple((p.name, *p.aliases) for p in places.values())
        result = _check(draft, proposal, records, catalog, fallback.queries)
    except (ValueError, KeyError):
        return original, fallback
    return original, result if result.accepted else fallback
