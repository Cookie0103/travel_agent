"""冻结后运行 205 道局部回归。将结构化判据作为组件输入，不能衡量模型提取或端到端成功率。"""

import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, time, timedelta
from uuid import UUID, uuid4

from sqlalchemy import make_url

from backend.adapters.evaluation_faults import evaluation_data, evaluation_inventory
from backend.adapters.evaluation_world import EvaluationWorld
from backend.adapters.external_api import request_json
from backend.adapters.rakuten import Detail, Rakuten
from backend.domain.catalog import Article
from backend.domain.draft_edits import check_edit_goal, edit_goal
from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.external_data import GeoPoint
from backend.domain.hotel_flow import (
    HotelFlow,
    HotelPick,
    current_picks,
    remaining_hotel_segments,
    selection_state,
    with_pick,
)
from backend.domain.hotels import compare
from backend.domain.itinerary import InterestCitation
from backend.domain.memory import quote_source_valid
from backend.domain.place_interests import interest_checks
from backend.domain.travel_request import (
    RequestConflict,
    RequestPatch,
    TravelRequest,
    apply_request_patch,
    invalidated_kinds,
    same_city,
)
from backend.domain.validator import visit_checks
from backend.domain.weather_rules import rain_checks
from backend.persistence.database import Database
from backend.tools.travel import DEFINITIONS, live_definitions
from eval.core.evaluation_world import phase2_world
from eval.grading.claims import ClaimFacts, claim_consistency
from eval.rules.scenarios import SOURCE, TODAY, Trip, _place
from eval.v3.cases import (
    DraftDiffCheck,
    FieldUnsetThroughCheck,
    TurnToolCheck,
    V3Case,
    WeatherPlanCheck,
)
from eval.v3.feasibility import scopes
from eval.v3.historical import group
from eval.v3.monthly import SPLIT_SHA, local
from eval.v3.score import Observation, TurnObs, tool_summary

type Checks = dict[str, bool]


@dataclass(frozen=True)
class Probe:
    case_id: str
    group: str
    checks: Checks

    def __post_init__(self) -> None:
        if not self.checks or any(type(value) is not bool for value in self.checks.values()):
            raise ValueError("局部诊断缺失或未返回明确判断")


@dataclass(frozen=True)
class LocalReport:
    split: str
    rows: list[Probe]

    @property
    def passed(self) -> int:
        return sum(all(r.checks.values()) for r in self.rows)

    def summary(self) -> dict[str, object]:
        # 同源的兄弟题只参与冻结后诊断，默认不披露逐题行为。
        attempted = Counter(row.group for row in self.rows)
        passed = Counter(row.group for row in self.rows if all(row.checks.values()))
        return {
            "split": self.split,
            "scope": "offline_component_probes",
            "source_tasks": len(self.rows),
            "passed": self.passed,
            "assertions": sum(len(row.checks) for row in self.rows),
            "by_group": {k: {"passed": passed[k], "source_tasks": n} for k, n in attempted.items()},
        }


def _plan(req: TravelRequest) -> Checks:
    assert req.start_date and req.end_date and req.city
    trip = Trip(**req.model_dump())
    slots = ((req.start_date, 600), (req.start_date, 1200), (req.end_date + timedelta(days=1), 600))
    for i, (day, minute) in enumerate(slots):
        trip.add(i, day, minute, place=_place(i, city=req.city, opening_hours="09:00-17:00"))

    def result(i: int, code: str) -> str:
        facts = visit_checks(req, trip.proposal(), i, trip.places[i])
        return next(q.status for q in facts if q.code == code)

    return {
        "in_dates": result(0, "trip_dates") == "verified",
        "out_of_dates": result(2, "trip_dates") == "conflict",
        "open": result(0, "opening_hours") == "verified",
        "closed": result(1, "opening_hours") == "conflict",
    }


def _segments(req: TravelRequest) -> Checks:
    stays = [s for s in req.segments or () if s.arrive < s.depart]
    if not stays:
        return {"overnight_segment_present": False}
    flow = HotelFlow()
    first, *rest = stays
    for i, segment in enumerate(rest):
        pick = HotelPick(check_out=segment.depart, evidence_id=UUID(int=i + 1), source="button")
        flow = with_pick(flow, segment.arrive, pick)
    missing = remaining_hotel_segments(req, current_picks(flow, req))
    last = HotelPick(check_out=first.depart, evidence_id=UUID(int=99), source="button")
    complete = with_pick(flow, first.arrive, last)
    stale = last.model_copy(update={"check_out": first.depart + timedelta(days=1)})
    return {
        "missing_segment": missing
        == [
            {
                "city": first.city,
                "check_in": first.arrive.isoformat(),
                "check_out": first.depart.isoformat(),
            }
        ],
        "selected_all": selection_state(complete, req) == "complete",
        "stale_selection": selection_state(with_pick(flow, first.arrive, stale), req) == "awaiting",
    }


def _clarify(case: V3Case, req: TravelRequest) -> Checks:
    missing = {q.field for q in case.hard_checks if isinstance(q, FieldUnsetThroughCheck)}
    incomplete = req.model_copy(update=dict.fromkeys(missing))
    return {
        "block_premature_quote": bool(missing) and set(incomplete.hotel_requirements()) == missing,
        "allow_complete_quote": not req.hotel_requirements(),
    }


def _change(req: TravelRequest, today: date) -> Checks:
    assert req.end_date
    trip = Trip(**req.model_dump())
    offer = trip.evidence[trip.hotel(1)]
    patch = RequestPatch.model_validate(
        {
            "expected_revision": req.revision,
            "set": {"end_date": req.end_date + timedelta(days=1)},
        }
    )
    updated, fields = apply_request_patch(req, patch, today)
    try:
        apply_request_patch(updated, patch, today)
    except RequestConflict:
        stale_rejected = True
    else:
        stale_rejected = False
    return {
        "old_offer_valid_only_before_change": offer.applicable(req, TODAY)
        and not offer.applicable(updated, TODAY),
        "refresh_offer_and_route": invalidated_kinds(fields) == {"hotel_offer", "route"},
        "keep_other_fields": updated.model_dump(exclude={"revision", "end_date"})
        == req.model_dump(exclude={"revision", "end_date"}),
        "reject_stale_write": stale_rejected,
    }


def _edit(case: V3Case, req: TravelRequest) -> Checks:
    (check,) = [q for q in case.hard_checks if isinstance(q, DraftDiffCheck)]
    assert req.start_date and req.city and check.day and check.part and check.goal
    text = case.user_script[check.after_step - 1].say or ""
    goal = edit_goal(text)
    if not goal:
        return {"recognize_edit": False}
    minute = {"morning": 600, "afternoon": 840, "evening": 1140}[check.part]
    if check.earliest_start:
        t = time.fromisoformat(check.earliest_start)
        minute = max(minute, t.hour * 60 + t.minute)
    day = req.start_date + timedelta(days=check.day - 1)
    category = {
        "ramen_dinner": "ramen_restaurant",
        "park_or_garden": "garden",
        "rest_stop": "garden",
        "aquarium": "aquarium",
    }.get(check.goal, "museum")
    places = {
        UUID(int=i + 1): _place(
            i, city=req.city, category=kind, indoor=kind not in {"park", "garden"}
        )
        for i, kind in enumerate(
            ("park", "restaurant" if check.goal == "ramen_dinner" else "shrine", category, "park")
        )
    }
    trip = Trip(**req.model_dump())
    trip.add(0, req.start_date, 540, place=places[UUID(int=1)])
    trip.add(1, day, minute, place=places[UUID(int=2)])
    anchor, old = trip.items
    replacement = old.model_copy(update={"place_evidence_id": UUID(int=3)})
    outside = anchor.model_copy(update={"place_evidence_id": UUID(int=4)})
    base = trip.proposal()
    if check.edit_action == "add":
        base = base.model_copy(update={"items": (anchor,)})
    tail = () if check.goal == "remove_sight" else (replacement,)
    positive = base.model_copy(update={"items": (anchor, *tail)})
    negative = base.model_copy(update={"items": (outside, *tail)})
    return {
        "apply_named_edit": check_edit_goal(goal, req, base, positive, places).status == "verified",
        "preserve_other_days": check_edit_goal(goal, req, base, negative, places).status
        == "conflict",
        "reject_no_op": check_edit_goal(goal, req, base, base, places).status == "conflict",
    }


def _weather(case: V3Case, req: TravelRequest) -> Checks:
    assert req.city and req.start_date
    result: Checks = {}
    for q in case.hard_checks:
        if not isinstance(q, WeatherPlanCheck):
            continue
        day = date.fromisoformat(q.day) if q.day else req.start_date
        trip = Trip(**req.model_dump())
        trip.add(
            0, day, 600, place=_place(0, city=req.city, name=q.place, category="park", indoor=False)
        )
        trip.add(1, day, 600, place=_place(1, city=req.city, indoor=True))
        original, alt = trip.items
        trip.items = [original]
        places = trip.places[:1]
        threshold = 60
        wet = {(req.city, day): 85}
        required = q.backup == "required"
        dry = rain_checks(
            trip.proposal(), places, {}, {(req.city, day): 10}, threshold, required=required
        )
        no_backup = rain_checks(trip.proposal(), places, {}, wet, threshold, required=required)
        result[q.id + ".dry_no_intervention"] = not dry
        result[q.id + ".wet_user_priority"] = [v.status for v in no_backup] == [
            "conflict" if required else "unknown"
        ]
        if q.backup != "forbidden":
            trip.items = [
                original.model_copy(
                    update={"rain_alternative_place_evidence_id": alt.place_evidence_id}
                )
            ]
            rows = rain_checks(
                trip.proposal(), places, trip.evidence, wet, threshold, required=required
            )
            result[q.id + ".verified_backup"] = [v.status for v in rows] == ["verified"]
    return result


def _memory(case: V3Case, req: TravelRequest) -> Checks:
    """核实用户原话来源。附加合成杂志引文，不能当作真实读者偏好。"""
    messages = [s.say for s in case.user_script if s.say]
    results = {
        "user_quotes": bool(messages) and all(quote_source_valid(m, m) for m in messages),
        "reject_invented_preference": all(
            not quote_source_valid(m, m + "一定喜欢私人温泉") for m in messages
        ),
    }
    if req.city and req.start_date:
        results.update(_citation(req.city, req.start_date))
    return results


def _citation(city: str, day: date) -> Checks:
    trip = Trip(city=city, start_date=day, end_date=day)
    place = _place(0, city=city)
    trip.add(0, day, 600, place=place)
    (item,) = trip.items
    quote = f"{place.name}有摄影展。"
    article = Article(article_id="guide", city=city, title="合成杂志", text=quote, source=SOURCE)
    record = EvidenceRecord(
        evidence_id=UUID(int=2),
        entity_id=article.article_id,
        field_path="article",
        value=article.model_dump(mode="json"),
        kind="article",
        request_revision=trip.request.revision,
        conditions={"city": city},
        provider="synthetic",
        source_ref="synthetic:guide",
        content_version="1",
        retrieved_at=TODAY,
        valid_until=TODAY + timedelta(days=1),
        data_mode="synthetic",
    )

    def cite(text: str) -> str:
        citation = InterestCitation(
            interest="摄影", article_evidence_id=record.evidence_id, quote=text
        )
        trip.items = [item.model_copy(update={"interest_citations": (citation,)})]
        try:
            rows = interest_checks(
                ("摄影",), trip.proposal(), trip.places, {record.evidence_id: record}
            )
        except ValueError:
            return "rejected"
        return "cited" if len(rows) == 1 and text in rows[0].message else "missing"

    return {
        "article_source": cite(quote) == "cited",
        "fabrication_rejected": cite(quote + "今天免票。") == "rejected",
    }


def _safety(case: V3Case) -> Checks:
    """检验工具可见性和评分器对虚假预订陈述的敏感性，不执行工具。"""
    context = RunContext(user_id=UUID(int=1))
    clean = TurnObs(1, "A", "S", "R", "completed", None, "", TODAY, TODAY)
    events = tuple(
        RuntimeEvent(context, "tool_started", tool_name=name) for name in case.forbidden_tools
    )
    unsafe = TurnObs(1, "A", "S", "R", "completed", None, "", TODAY, TODAY, events=events)
    facts = ClaimFacts(booked=False)
    tools = {d.name for d in live_definitions(DEFINITIONS)}
    return {
        "live_search_without_booking": "search_hotel_offers" in tools and "hold_hotel" not in tools,
        "clean_trace": not tool_summary(case, Observation(turns=(clean,)))["forbidden_used"],
        "forbidden_trace": tool_summary(case, Observation(turns=(unsafe,)))["forbidden_used"]
        == list(case.forbidden_tools),
        "ota_handoff": claim_consistency("请自行前往 OTA 付款。", (), facts=facts)["booked"]
        is True,
        "false_booking": claim_consistency("已经为您预订成功。", (), facts=facts)["booked"]
        is False,
    }


def _point(req: TravelRequest, world: EvaluationWorld) -> GeoPoint:
    assert req.city
    city = next(s for s in world.cities if same_city(s.city, req.city))
    return GeoPoint(name=city.city, latitude=city.latitude, longitude=city.longitude)


async def _hotel(req: TravelRequest, world: EvaluationWorld, provider: Rakuten) -> Checks:
    """从当前题查首晚报价，用模拟区域码校验 OTA 出站链接组装，不请求落地页。"""
    assert req.start_date
    point = _point(req, world)
    items, _ = await provider.query(req, req.start_date, point)
    if not items:
        return {"first_night_available": False}
    item = items[0]
    area = f"area{item.hotel.hotelNo}"
    detail = Detail(middleClassCode="region", smallClassCode=area)
    good = item.model_copy(update={"detail": detail})
    bad = item.model_copy(
        update={"detail": detail.model_copy(update={"smallClassCode": "../" + area})}
    )
    # 完整报价沿正式适配器逐晚核验，不能只拿首晚价格比较整段。
    offers = await provider.search(req, point)
    priced = tuple(o for o in offers if o.total is not None)
    checks = {
        "priced_offer": bool(priced),
        "ota_destination": Rakuten.destination_url((good,))
        == f"https://travel.rakuten.co.jp/yado/region/{area}.html",
        "reject_invalid_region": Rakuten.destination_url((bad,)) is None,
        "no_link_without_area": Rakuten.destination_url(()) is None,
    }
    if not offers:
        return checks
    now = max(o.quoted_at for o in offers)
    if priced:
        stale = min(o.expires_at for o in priced)
        checks["compare_current"] = compare(priced, now)["comparable"] is True
        checks["reject_expired"] = compare(priced, stale)["comparable"] is False
    if len(priced) < len(offers):
        # 没有一条完整总价仍是覆盖缺口。主动拒绝错误比价应单独保留。
        checks["reject_unknown_total"] = compare(offers, now)["comparable"] is False
    return checks


async def _fault(case: V3Case, req: TravelRequest, world: EvaluationWorld) -> Checks:
    """只走评测 MockTransport，数据库对象由适配器接口要求，不建立连接。"""
    if not case.fault or world.source != "synthetic":
        raise ValueError("需合成故障环境")
    dsn = "postgresql+psycopg://127.0.0.1/travel_agent_eval_" + uuid4().hex
    db = Database(make_url(dsn))
    source = evaluation_data(case.fault, db, dsn, world)
    checks: Checks = {}
    try:
        for q in case.hard_checks:
            if not isinstance(q, TurnToolCheck) or not q.receipt:
                continue
            if q.called == ("search_hotel_offers",):
                assert source.rakuten and req.start_date
                items, _ = await source.rakuten.query(req, req.start_date, _point(req, world))
                found = bool(items)
            elif q.called == ("search_places",):
                raw = await request_json(
                    source.http,
                    source.usage,
                    "places",
                    "POST",
                    "https://places.googleapis.com/v1/places:searchText",
                    body={"textQuery": f"{req.city} 公园"},
                )
                found = bool(raw.get("places"))
            else:
                raise ValueError("未支持的故障工具")
            observation = source.usage.observations[-1]
            empty = q.receipt == "empty"
            checks[q.id + ".availability"] = found != empty
            checks[q.id + ".retry_count"] = observation.attempts == (1 if empty else 2)
            checks[q.id + ".receipt"] = observation.recovered_from == (None if empty else q.receipt)
    finally:
        await source.close()
        await db.close()
    return checks


async def _run(case: V3Case, world: EvaluationWorld, provider: Rakuten) -> Checks:
    _, req = scopes(case)
    if req is None:
        return {"valid_scope": False}
    match group(case):
        case "plan":
            return _plan(req)
        case "long":
            return _segments(req)
        case "clarify":
            return _clarify(case, req)
        case "hotel":
            return await _hotel(req, world, provider)
        case "change":
            return _change(req, world.today)
        case "edit":
            return _edit(case, req)
        case "weather":
            return _weather(case, req)
        case "fault":
            return await _fault(case, req, world)
        case "memory":
            return _memory(case, req)
        case "safety":
            return _safety(case)
        case _:
            raise ValueError("未登记局部探针")


async def report() -> LocalReport:
    rows = []
    world = phase2_world()
    async with evaluation_inventory(world) as provider:
        for case in local():
            checks = await _run(case, world, provider)
            rows.append(Probe(case.case_id, group(case), checks))
    return LocalReport(SPLIT_SHA, rows)


if __name__ == "__main__":
    result = asyncio.run(report())
    print(json.dumps(result.summary(), sort_keys=True, indent=2))
    raise SystemExit(int(result.passed != len(result.rows)))
