"""离线雨备修复。调用者确认本次雨备委托，只增加备选引用，不替换原活动。"""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from backend.domain.catalog import SIGHTSEEING_CATEGORIES, Place, PlaceSearchInput, search
from backend.domain.evidence import EvidenceRecord, evidence_conditions
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.regional_rules import RESERVATIONS, place_opening_state
from backend.domain.repair import item_index
from backend.domain.schedule_rules import DEFAULT_SCHEDULE_LIMITS
from backend.domain.travel_request import cities_on, city_key, same_city
from eval.evolve.draft_examples import catalog
from eval.evolve.stage_evolution import _facts
from eval.v3.stage_replay import CheckedStage, StageState

_RAIN = {"rain_plan", "rain_plan_required"}


@dataclass(frozen=True)
class Need:
    index: int
    city: str
    start: datetime
    end: datetime
    excluded: tuple[str, ...]


@dataclass(frozen=True)
class Result:
    stage: CheckedStage
    changed: tuple[int, ...] = ()
    needs: tuple[Need, ...] = ()
    reason: str = "unchanged"


def _gaps(stage: CheckedStage) -> tuple[Need, ...]:
    state = stage.state
    places, _ = _facts(state)
    used = tuple(sorted({p.place_id for p in places.values()}))
    forecasts = {(city_key(c), day): v for (c, day), v in (state.conditions.weather or {}).items()}
    needs = []
    for check in stage.report.checks:
        if check.code not in _RAIN or check.status == "verified":
            continue
        index = item_index(check.subject)
        if index is None:
            continue
        item = state.proposal.items[index]
        place = places[item.place_evidence_id]
        day = item.start.astimezone(TOKYO).date()
        rain = forecasts.get((city_key(place.city), day))
        # 天气本身或室内外属性不明时，补地点无法解决问题。
        if (
            rain is not None
            and rain >= DEFAULT_SCHEDULE_LIMITS.rain_threshold
            and place.indoor is False
            and item.end > item.start
            and any(same_city(place.city, city) for city in cities_on(state.request, day))
        ):
            city = state.request.city
            destination = city if city and same_city(city, place.city) else place.city
            needs.append(Need(index, destination, item.start, item.end, used))
    return tuple(needs)


def _names(place: Place) -> set[tuple[str, str]]:
    return {
        (city_key(place.city), place_name_key(s)) for s in (place.name, *place.aliases) if s.strip()
    }


_RESERVED = {(city, place_name_key(name)) for city, names, _, _ in RESERVATIONS for name in names}


def _eligible(place: Place, need: Need) -> bool:
    return (
        place.indoor is True
        and not place.reservation_required
        and not (_names(place) & _RESERVED)
        and place.category.strip().casefold() in SIGHTSEEING_CATEGORIES
        and place.place_id not in need.excluded
        and same_city(place.city, need.city)
        and place_opening_state(place, need.start, need.end) == "open"
    )


def _pool(
    state: StageState, available: tuple[EvidenceRecord, ...]
) -> dict[str, tuple[Place, EvidenceRecord]]:
    """同一编号的矛盾证据全部排除，不根据输入排序选择有利版本。"""
    existing = set(state.proposal.evidence_ids())
    protected, _ = _facts(state)
    records: dict[str, tuple[Place, EvidenceRecord]] = {}
    by_id = {r.evidence_id: r for r in available}
    ambiguous = {r.evidence_id for r in available if by_id[r.evidence_id] != r}
    conflicts = set()
    for record in available:
        if (
            record.kind != "place"
            or record.evidence_id in existing
            or record.evidence_id in ambiguous
        ):
            continue
        try:
            places, _ = _facts(replace(state, records=(record,)))
            place = places[record.evidence_id]
        except (KeyError, ValueError):
            continue
        previous = records.get(place.place_id)
        if previous and previous[0] != place:
            conflicts.add(place.place_id)
        if not previous or previous[1].retrieved_at < record.retrieved_at:
            records[place.place_id] = (place, record)
    all_places = [*protected.values(), *(p for p, _ in records.values())]
    names = Counter(name for p in all_places for name in _names(p))
    sources = Counter(p.source.source_ref for p in all_places)
    return {
        key: (p, r)
        for key, (p, r) in records.items()
        if key not in conflicts
        and sources[p.source.source_ref] == 1
        and all(names[name] == 1 for name in _names(p))
    }


def _assign(
    state: StageState, needs: tuple[Need, ...], available: tuple[EvidenceRecord, ...]
) -> dict[int, EvidenceRecord]:
    """按场馆做二分匹配。可重新分配本次待选场馆，既有合格备选保持不变。"""
    choices: dict[int, list[str]] = {n.index: [] for n in needs}
    records = _pool(state, available)
    for place, _ in records.values():
        for need in needs:
            if _eligible(place, need):
                choices[need.index].append(place.place_id)
    owners: dict[str, int] = {}

    def match(index: int, seen: set[str]) -> bool:
        for key in choices[index]:
            if key in seen:
                continue
            seen.add(key)
            if key not in owners or match(owners[key], seen):
                owners[key] = index
                return True
        return False

    for index in sorted(choices, key=lambda i: len(choices[i])):
        match(index, set())
    return {index: records[key][1] for key, index in owners.items()}


def _replay(stage: CheckedStage, matched: dict[int, EvidenceRecord]) -> CheckedStage:
    state = stage.state
    refs = {r.evidence_id: r for r in state.records}
    items = list(state.proposal.items)
    for index, r in matched.items():
        if r.evidence_id in refs:
            raise ValueError("地点证据编号冲突")
        refs[r.evidence_id] = r
        items[index] = items[index].model_copy(
            update={"rain_alternative_place_evidence_id": r.evidence_id}
        )
    proposal = state.proposal.model_copy(update={"items": tuple(items)})
    updated = replace(
        state, proposal=proposal, records=tuple(refs[k] for k in proposal.evidence_ids())
    )
    report = updated.replay()
    targets = {f"item:{index}" for index in matched}
    before = stage.report
    if report.known_cost != before.known_cost or report.estimated_cost != before.estimated_cost:
        raise ValueError("不允许改变费用")
    for old, new in zip(before.checks, report.checks, strict=True):
        if old.code in _RAIN and old.subject in targets:
            if (new.subject, new.code, new.status) != (old.subject, old.code, "verified"):
                raise ValueError("雨备未通过同版校验")
        elif old != new:
            raise ValueError("无关检查发生变化")
    return CheckedStage(updated, report)


def _status(stage: CheckedStage, *, changed: bool) -> str:
    if any(c.code in _RAIN and c.status != "verified" for c in stage.report.checks):
        return "unverified_rain"
    return "verified" if changed else "no_actionable_gap"


def recover(
    stage: CheckedStage, available: tuple[EvidenceRecord, ...] = (), *, authorized: bool = False
) -> Result:
    """已有雨备授权时核对户外项目。补搜后把所有新旧选项交给原稿，允许重新分配。"""
    if authorized is not True:
        return Result(stage, reason="not_authorized")
    try:
        stage.verify()
        needs = _gaps(stage)
        if not needs:
            return Result(stage, reason=_status(stage, changed=False))
        matched = _assign(stage.state, needs, available)
        if not matched:
            return Result(stage, needs=needs, reason="search_required")
        updated = _replay(stage, matched)
        remaining = _gaps(updated)
        return Result(
            updated,
            tuple(sorted(matched)),
            remaining,
            "search_required" if remaining else _status(updated, changed=True),
        )
    except (KeyError, ValueError, OverflowError):
        return Result(stage, reason="unverified_input_or_change")


def local_search(stage: CheckedStage, needs: tuple[Need, ...]) -> tuple[EvidenceRecord, ...]:
    """离线全目录按时段筛选，每城最多返回八个。仅作模拟，不能推断线上召回或交付。"""
    if not needs:
        return ()
    stage.verify()
    valid = _gaps(stage)
    if not set(needs) <= set(valid):
        raise ValueError("只能按同版校验中实际缺失的时段检索")
    state = stage.state
    rows = [
        p.model_dump(mode="json") for p in catalog().values() if any(_eligible(p, n) for n in needs)
    ]
    results = []
    for city in dict.fromkeys(n.city for n in needs):
        for raw in search(rows, PlaceSearchInput(city=city, indoor=True, limit=8)):
            place = Place.model_validate(raw)
            source = place.source
            if source.retrieved_at > state.observed:
                continue
            results.append(
                EvidenceRecord(
                    evidence_id=uuid5(
                        NAMESPACE_URL,
                        f"synthetic:rain:{state.observed.isoformat()}:{state.request.revision}:{place.place_id}",
                    ),
                    entity_id=place.place_id,
                    field_path="catalog",
                    value=place.model_dump(mode="json"),
                    kind="place",
                    request_revision=state.request.revision,
                    conditions=evidence_conditions(state.request, "place"),
                    provider=source.provider,
                    source_ref=source.source_ref,
                    content_version=source.content_version,
                    retrieved_at=state.observed,
                    valid_until=state.observed + timedelta(hours=24),
                    data_mode="synthetic",
                )
            )
    return tuple(results)
