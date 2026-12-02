"""公开开发回归，基于展示记录、已持久化草稿与场馆证据评判定点替换。"""

from collections.abc import Collection, Mapping
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.itinerary import RouteEstimate
from backend.domain.opening_hours import venue_timezone
from backend.domain.plans import PlanDraft


def delivered_indoor_replacement(
    before: PlanDraft,
    after: PlanDraft,
    target_id: UUID,
    places: Mapping[UUID, Place],
    routes: Mapping[UUID, RouteEstimate],
    displayed_drafts: Collection[str],
    formal_version: int,
) -> bool:
    old, new = before.content.items, after.content.items
    if (
        formal_version != 0
        or before.base_version != 0
        or after.base_version != 0
        or before.plan_id != after.plan_id
        or after.source_draft_id != before.draft_id
        or after.draft_id == before.draft_id
        or str(after.draft_id) not in displayed_drafts
        or [i.item_id for i in old] != [i.item_id for i in new]
        or before.content.hotel_evidence_id != after.content.hotel_evidence_id
        or before.content.hotel_stays != after.content.hotel_stays
    ):
        return False
    index = next((i for i, item in enumerate(old) if item.item_id == target_id), None)
    if index is None or old[index].locked:
        return False
    source = places.get(old[index].place_evidence_id)
    candidate = places.get(new[index].place_evidence_id)
    if (
        not source
        or not candidate
        or source.place_id == candidate.place_id
        or candidate.indoor is not True
        or not candidate.field_sources.get("indoor")
    ):
        return False
    local = venue_timezone(candidate.city)
    for i, (previous, current) in enumerate(zip(old, new, strict=True)):
        allowed: set[str] = set()
        if i == index:
            allowed.update(("place_evidence_id", "note", "rain_alternative_place_evidence_id"))
        if (
            i in (index, index + 1)
            and i > 0
            and new[i - 1].start.astimezone(local).date() == current.start.astimezone(local).date()
        ):
            allowed.add("route_evidence_id")
            route = routes.get(current.route_evidence_id) if current.route_evidence_id else None
            start_place, end_place = (
                places.get(new[i - 1].place_evidence_id),
                places.get(current.place_evidence_id),
            )
            if (
                not route
                or current.route_evidence_id == previous.route_evidence_id
                or not start_place
                or not end_place
                or (route.from_place_id, route.to_place_id)
                != (start_place.place_id, end_place.place_id)
                or route.departure != new[i - 1].end
            ):
                return False
        if previous.model_dump(exclude=allowed) != current.model_dump(exclude=allowed):
            return False
    return True
