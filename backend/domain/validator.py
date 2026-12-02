"""纯代码校验行程；区分已满足、未知与硬冲突，给SDK具体修复反馈而不代写模型循环。"""

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from backend.domain.catalog import (
    SIGHTSEEING_CATEGORIES,
    TRANSIT_STOPS,
    VISIT_DURATION_RANGES,
    Place,
    district_status,
)
from backend.domain.choices import recognized_constraint_group
from backend.domain.evidence import EvidenceRecord, evidence_conditions
from backend.domain.hotel_recovery import budget_price, exceeds_cap, nightly_price, nightly_upper
from backend.domain.hotels import HotelOffer
from backend.domain.itinerary import (
    CheckStatus,
    ItineraryProposal,
    RouteEstimate,
    ValidationCheck,
    ValidationReport,
)
from backend.domain.opening_hours import TOKYO, venue_timezone
from backend.domain.plans import stays_of
from backend.domain.regional_rules import (
    context_checks,
    last_admission,
    place_opening_state,
    stay_timing_checks,
)
from backend.domain.schedule_rules import (
    DEFAULT_SCHEDULE_LIMITS,
    ScheduleLimits,
    condition_time,
    daily_route_checks,
    hotel_return_checks,
    must_visit_checks,
    required_places,
    room_preference_checks,
    time_checks,
)
from backend.domain.travel_request import (
    Transport,
    TravelRequest,
    budget_scope,
    cities_on,
    lodging_budget_relation,
    pace_of,
    same_city,
    segment_request,
    trip_segments,
)
from backend.domain.weather_rules import RainForecast, is_rain_requirement, rain_checks


def check(subject: str, status: CheckStatus, code: str, message: str) -> ValidationCheck:
    return ValidationCheck(subject=subject, status=status, code=code, message=message)


def hhmm(value: datetime) -> str:
    return value.astimezone(TOKYO).strftime("%H:%M")


def traced(
    entry: ValidationCheck, proposal: ItineraryProposal, index: int, times: str = ""
) -> ValidationCheck:
    """附加只含序号与时刻的TRACE标签：d{第几天}i{当天第几项}（均从1起）。"""
    dates = [item.start.astimezone(TOKYO).date() for item in proposal.items]
    day = len(dict.fromkeys(dates[: index + 1]))
    position = dates[: index + 1].count(dates[index])
    return entry.tagged(f"{entry.code}:{entry.status}@d{day}i{position}{times}")


def validate_itinerary(
    request: TravelRequest,
    proposal: ItineraryProposal,
    records: tuple[EvidenceRecord, ...],
    now: datetime,
    *,
    transport_default: Transport | None = None,
    schedule_limits: ScheduleLimits = DEFAULT_SCHEDULE_LIMITS,
    weather: RainForecast | None = None,
    place_catalog: Iterable[tuple[str, ...]] = (),
) -> ValidationReport:
    """transport_default：request未写交通时，已确认的交通偏好作为路段应有的交通方式。"""
    evidence = {record.evidence_id: record for record in records}
    if proposal.expected_revision != request.revision:
        raise ValueError("行程条件版本已变化")
    if set(proposal.evidence_ids()) != set(evidence) or any(
        not record.applicable(request, now) for record in records
    ):
        raise ValueError("行程证据缺失或已失效")
    checks: list[ValidationCheck] = []
    places: list[Place | None] = []
    for index, item in enumerate(proposal.items):
        record = evidence[item.place_evidence_id]
        if record.kind != "place":
            raise ValueError("地点引用必须是place证据")
        place = Place.model_validate(record.value) if record.status == "verified" else None
        if place and place.place_id != record.entity_id:
            raise ValueError("地点证据实体不一致")
        places.append(place)
        checks.extend(visit_checks(request, proposal, index, place))
        checks.extend(
            route_checks(request, proposal, index, evidence, request.transport or transport_default)
        )
    checks.extend(sightseeing_checks(request, proposal, places))
    checks.extend(meal_checks(request, proposal))
    known, estimated, costs = budget_checks(request, proposal, evidence, now, places=places)
    checks.extend(costs)
    measured = time_checks(request, proposal, schedule_limits)
    measured.extend(must_visit_checks(request, places, place_catalog))
    measured.extend(room_preference_checks(request, proposal, evidence))
    measured.extend(daily_route_checks(proposal, places, evidence, schedule_limits))
    measured.extend(hotel_return_checks(request, proposal, places, evidence))
    rain_required = any(is_rain_requirement(text) for text in request.hard_constraints)
    if weather is not None or rain_required:
        measured.extend(
            rain_checks(
                proposal,
                places,
                evidence,
                weather or {},
                schedule_limits.rain_threshold,
                required=rain_required,
            )
        )
    checks.extend(measured)
    checks.extend(context_checks(proposal, places))
    checks.extend(stay_timing_checks(request, proposal, places, evidence))
    checks.extend(constraint_checks(request, {entry.code for entry in measured}))
    states = {entry.status for entry in checks}
    status: Literal["complete", "partial", "conflict"] = (
        "conflict" if "conflict" in states else "partial" if "unknown" in states else "complete"
    )
    return ValidationReport(
        status=status, checks=tuple(checks), known_cost=known, estimated_cost=estimated
    )


def constraint_checks(request: TravelRequest, measured: set[str]) -> list[ValidationCheck]:
    covered = {
        "arrival": "arrival_boundary",
        "departure": "departure_boundary",
        "lodging": "room_preference",
        "smoking": "room_preference",
        "bed": "room_preference",
    }
    checks: list[ValidationCheck] = []
    hard = set(request.hard_constraints)
    for index, text in enumerate(
        dict.fromkeys((*request.hard_constraints, *request.soft_constraints))
    ):
        group = recognized_constraint_group(text)
        if group is None:
            group = next(
                (
                    role
                    for role in covered
                    if role in {"arrival", "departure"} and condition_time(text, role) is not None
                ),
                None,
            )
        if group is not None:
            pending = (
                text in hard
                and group in covered
                and covered[group] not in measured
                and not text.endswith("无要求")
            )
            checks.append(
                check(
                    f"constraint:{group}",
                    "unknown" if pending else "verified",
                    "recognized_constraint",
                    "已识别结构化硬条件，实际时段或房型仍需核对。"
                    if pending
                    else "已识别结构化条件。",
                )
            )
        elif text in hard and not (required_places(text) or is_rain_requirement(text)):
            checks.append(
                check(
                    f"constraint:{index}",
                    "unknown",
                    "free_text_constraints",
                    "该项自由文本硬条件未核实，需保留并明确说明。",
                )
            )
    return checks


def sightseeing_checks(
    request: TravelRequest, proposal: ItineraryProposal, places: list[Place | None]
) -> list[ValidationCheck]:
    """重复游览是硬冲突；密度仅提醒，不把酒店/餐食/交通或未知类别当景点。"""
    by_day: dict[date, list[str]] = {}
    by_place: dict[str, list[tuple[date, str, int]]] = {}
    checks: list[ValidationCheck] = []
    districts = {rule.date: rule.district for rule in request.day_districts}
    for index, (item, place) in enumerate(zip(proposal.items, places, strict=True)):
        if place is None:
            continue
        category = place.category.strip().casefold()
        if category not in SIGHTSEEING_CATEGORIES:
            continue
        day = item.start.astimezone(venue_timezone(place.city)).date()
        by_day.setdefault(day, []).append(place.place_id)
        by_place.setdefault(place.place_id, []).append((day, place.name, index))
        if district := districts.get(day):
            status = district_status(place, request.city or "", district)
            observed = place.district if status != "unknown" else "待核实"
            checks.append(
                check(
                    f"item:{index}",
                    status,
                    "day_district",
                    f"{day}要求在{district}游览，{place.name}的行政区为{observed}。",
                )
            )
    limits = {"慢节奏": 3, "标准": 5, "特种兵": 8}
    pace = pace_of(request) or ""
    limit = limits.get(pace, 5)
    if request.start_date is not None and request.end_date is not None:
        incomplete = {request.start_date, request.end_date} | {
            segment.arrive for segment in trip_segments(request)[1:]
        }
        minimum = {"慢节奏": 2, "标准": 4, "特种兵": 6}.get(pace)
        if minimum is not None:
            # 空白完整日按区间汇总，工作量只随项目/段数增长，不随无上限日期跨度增长。
            boundaries = sorted(
                incomplete
                | {day for day in by_day if request.start_date <= day <= request.end_date}
            )
            for previous_day, next_day in zip(boundaries[:-1], boundaries[1:], strict=True):
                if next_day - previous_day > timedelta(days=1):
                    first, last = previous_day + timedelta(days=1), next_day - timedelta(days=1)
                    checks.append(
                        check(
                            f"day:{first.isoformat()}",
                            "unknown",
                            "pace_too_sparse",
                            f"节奏提醒：{first.isoformat()}—{last.isoformat()}完整日"
                            f"没有已知景点，低于{pace}建议的每日{minimum}个；"
                            "请补充不同景点或确认留白。首末日和转场日已放宽。",
                        )
                    )
        for day, visits in by_day.items():
            if minimum is not None and day not in incomplete and len(visits) < minimum:
                checks.append(
                    check(
                        f"day:{day.isoformat()}",
                        "unknown",
                        "pace_too_sparse",
                        f"节奏提醒：{day.isoformat()}为完整日，只有{len(visits)}个已知景点，"
                        f"低于{pace}建议的{minimum}个；请补充不同景点或确认留白。"
                        "首末日和转场日已放宽，不按未查询的航班/车次时刻推算。",
                    )
                )
    for index in range(1, len(proposal.items)):
        previous, current = proposal.items[index - 1 : index + 1]
        previous_place, current_place = places[index - 1 : index + 1]
        day = current.start.astimezone(TOKYO).date()
        if (
            previous.start.astimezone(TOKYO).date() == day
            and previous.end.astimezone(TOKYO).date() == day
            and previous_place is not None
            and current_place is not None
            and same_city(previous_place.city, current_place.city)
            and current.start - previous.end > timedelta(hours=3)
        ):
            checks.append(
                check(
                    f"day:{day.isoformat()}",
                    "unknown",
                    "day_gap",
                    f"安排提醒：{day.isoformat()}同城相邻两项之间"
                    f"{hhmm(previous.end)}—{hhmm(current.start)}空白超过3小时；"
                    "请补充安排或说明休息，不将空白解释成已查询交通耗时。",
                )
            )
    for day, visits in by_day.items():
        if len(visits) > limit:
            guidance = (
                f"超过{pace}每日{limit}个的建议上限，请确认或减少景点。"
                if pace in limits
                else "密度较高且节奏未确认，请在对话里确认或调整。"
            )
            checks.append(
                check(
                    f"day:{day.isoformat()}",
                    "unknown",
                    "pace_warning",
                    f"节奏提醒：{day.isoformat()}安排{len(visits)}个已知景点，{guidance}",
                )
            )
    missing_visits = {rule.place_name: set(rule.dates) for rule in request.repeat_visits}
    bound_places: dict[str, str] = {}
    for place_id, repeated in by_place.items():
        first_place = places[repeated[0][2]]
        assert first_place is not None
        names = missing_visits.keys() & {first_place.name, *first_place.aliases}
        if names:
            same_place = all(bound_places.get(name, place_id) == place_id for name in names)
            if same_place:
                bound_places.update(dict.fromkeys(names, place_id))
            for day, place_name, index in repeated:
                if same_place and any(day in missing_visits[name] for name in names):
                    for name in names:
                        missing_visits[name].discard(day)
                else:
                    checks.append(
                        check(
                            f"item:{index}",
                            "conflict",
                            "repeated_place_warning",
                            f"{day}游览{place_name}超出旅客点名的日期或次数，请替换这一项。",
                        )
                    )
            continue
        if len(repeated) > 1:
            dates = "、".join(dict.fromkeys(day.isoformat() for day, _, _ in repeated))
            checks.append(
                check(
                    f"place:{place_id}",
                    "conflict",
                    "repeated_place_warning",
                    f"重复景点冲突：{repeated[0][1]}安排{len(repeated)}次（{dates}）。"
                    "保留一次，把其余游览替换为全行程未使用的景点；候选不足时补搜不同景点，"
                    "不得改名称或换同地点的证据掩盖重复。替换后重新estimate_routes检查相邻路段；"
                    "无可用候选则暂存并如实说明仍重复（服务端可能自动去掉后一次），不确认保存。",
                )
            )
    for name, remaining in missing_visits.items():
        for day in sorted(remaining):
            checks.append(
                check(
                    f"day:{day}",
                    "conflict",
                    "required_visit_missing",
                    f"{day}缺少用户指定的{name}游览，请保留其他日期的安排并补齐。",
                )
            )
    return checks


MEALS = (
    ("早饭", time(7), time(8), 1),
    ("午饭", time(12), time(14), 2),
    ("晚饭", time(18), time(20), 2),
)


def meal_checks(request: TravelRequest, proposal: ItineraryProposal) -> list[ValidationCheck]:
    """用餐时间只提示不阻断：早饭前1小时、午饭/晚饭各2小时空档；不查餐厅，首末日放宽。"""
    days: dict[date, list[tuple[datetime, datetime]]] = {}
    for item in proposal.items:
        start, end = item.start.astimezone(TOKYO), item.end.astimezone(TOKYO)
        days.setdefault(start.date(), []).append((start, end))
    short: list[str] = []
    for day, spans in days.items():
        if day in (request.start_date, request.end_date):
            continue
        spans.sort()
        for name, window_start, window_end, hours in MEALS:
            low, high = (datetime.combine(day, t, TOKYO) for t in (window_start, window_end))
            need = timedelta(hours=hours)
            if name == "早饭":  # 07:00起算，首项开始前须留1小时
                missing = spans[0][0] - low < need
            else:
                touched = any(start < high and end > low for start, end in spans)
                edges = [
                    datetime.combine(day, time(6), TOKYO),
                    *(p for span in spans for p in span),
                ]
                edges.append(datetime.combine(day, time(23), TOKYO))
                gaps = zip(edges[0::2], edges[1::2], strict=True)
                missing = touched and not any(
                    g1 - g0 >= need and g0 < high and g1 > low for g0, g1 in gaps
                )
            if missing:
                short.append(f"{day:%m-%d}{name}")
    if not short:
        return []
    return [
        check(
            "meals",
            "unknown",
            "meal_time",
            f"用餐时间提示：{'、'.join(short[:4])}没有留出足够空档（早饭1小时、午饭2小时约12–14点、"
            "晚饭2小时）；只需在时间上留白，不要搜索餐厅。",
        )
    ]


def visit_checks(
    request: TravelRequest, proposal: ItineraryProposal, index: int, place: Place | None
) -> list[ValidationCheck]:
    item = proposal.items[index]
    subject = f"item:{index}"
    zone = venue_timezone(place.city if place else request.city or "")
    start, end = item.start.astimezone(zone), item.end.astimezone(zone)
    checks: list[ValidationCheck] = []
    if end <= start:
        return [check(subject, "conflict", "visit_duration", "停留结束必须晚于开始")]
    if place is not None:
        bounds = VISIT_DURATION_RANGES.get(place.category.strip().casefold())
        if bounds:
            lower, upper = (timedelta(minutes=minutes) for minutes in bounds)
            duration = end - start
            if duration < lower or duration > upper:
                checks.append(
                    traced(
                        check(
                            subject,
                            "conflict"
                            if duration < lower / 2 or duration > upper * 2
                            else "unknown",
                            "visit_duration_range",
                            f"停留建议：{place.name}（{place.category}）安排"
                            f"{duration.total_seconds() / 60:g}分钟，"
                            f"建议区间{bounds[0]}–{bounds[1]}分钟；"
                            "请调整安排并重新核对相邻路线。建议区间不代表已核实营业时间。",
                        ),
                        proposal,
                        index,
                        f" start={hhmm(item.start)} end={hhmm(item.end)}",
                    )
                )
    if request.start_date is None or request.end_date is None:
        checks.append(check(subject, "unknown", "trip_dates", "旅行日期未完整确认"))
    elif start.date() < request.start_date or end.date() > request.end_date:
        checks.append(
            check(subject, "conflict", "trip_dates", "停留超出当前旅行日期，按地点当地时间检查")
        )
    else:
        checks.append(check(subject, "verified", "trip_dates", "停留日期符合旅行范围"))
    if place is None:
        checks.append(check(subject, "unknown", "place_source", "地点证据缺来源，不能认定事实"))
    elif request.segments:
        allowed = cities_on(request, start.date())
        if not any(same_city(city, place.city) for city in allowed):
            checks.append(
                check(
                    subject,
                    "conflict",
                    "city",
                    "地点不属于当天允许的城市：" + "、".join(sorted(allowed)),
                )
            )
    elif request.city != place.city:
        checks.append(
            check(
                subject,
                "conflict" if request.city else "unknown",
                "city",
                "地点城市与当前条件不一致或城市未确认",
            )
        )
    if index and proposal.items[index - 1].end > item.start:
        checks.append(
            check(
                subject, "conflict", "overlap", "停留与前一项重叠或列表未按时间排序，不能重复安排"
            )
        )
    state = place_opening_state(place, item.start, item.end) if place else "unknown"
    last_entry = last_admission(place) if place else None
    opening_status: CheckStatus = (
        "verified" if state == "open" else "conflict" if state == "closed" else "unknown"
    )
    message = {
        "open": "快照营业时间覆盖整段停留",
        "closed": "快照营业时间不覆盖停留，请修改日期/时段或地点",
        "unknown": "营业时间缺失或语法未支持，不能认定营业",
    }[state]
    if state == "closed" and last_entry and start.time() > last_entry:
        message = f"已超过该景点 {last_entry:%H:%M} 的最晚入场时刻，请调整本项并更新受影响路段。"
    elif state == "closed":
        assert place is not None and place.opening_hours is not None
        # 反馈使用同一来源快照，给出冲突时段；不计算或猜测新的营业时间。
        hours = place.opening_hours[:200] + (
            "…（已截短）" if len(place.opening_hours) > 200 else ""
        )
        message = (
            f"当地时间停留{start:%Y-%m-%d %H:%M}—{end:%Y-%m-%d %H:%M}"
            f"不在来源快照营业时间内（{hours}）；请修改日期/时段或地点，"
            "调整后重新估算受影响的相邻路段"
        )
    opening = check(subject, opening_status, "opening_hours", message)
    checks.append(
        traced(opening, proposal, index, f" start={hhmm(item.start)} end={hhmm(item.end)}")
        if state == "closed"
        else opening
    )
    if (
        request.departure_time
        and (index == 0 or proposal.items[index - 1].end.astimezone(zone).date() < start.date())
        and start.timetz().replace(tzinfo=None) < request.departure_time
    ):
        checks.append(
            check(subject, "conflict", "departure_time", "当天首项早于用户明确的出发时刻")
        )
    return checks


def route_checks(
    request: TravelRequest,
    proposal: ItineraryProposal,
    index: int,
    evidence: dict[UUID, EvidenceRecord],
    transport: Transport | None,
) -> list[ValidationCheck]:
    item = proposal.items[index]
    subject = f"route:{index - 1}->{index}"
    previous = proposal.items[index - 1] if index else None
    if (
        previous is None
        or previous.end.astimezone(TOKYO).date() < item.start.astimezone(TOKYO).date()
    ):
        return (
            [
                traced(
                    check(
                        subject,
                        "conflict",
                        "route_unexpected",
                        "当天首项不带路段：请去掉该项的route_evidence_id"
                        "（路段只接在同一天前一项之后）",
                    ),
                    proposal,
                    index,
                )
            ]
            if item.route_evidence_id
            else []
        )
    if item.route_evidence_id is None:
        return [check(subject, "unknown", "route_missing", "缺少前后地点路段，不猜测可以及时到达")]
    record = evidence[item.route_evidence_id]
    if record.kind != "route":
        raise ValueError("路段引用必须是route证据")
    if record.status == "unknown":
        return [check(subject, "unknown", "route_source", "路段缺来源，不使用其耗时和费用")]
    route = RouteEstimate.model_validate(record.value)
    endpoints = (
        evidence[previous.place_evidence_id].entity_id,
        evidence[item.place_evidence_id].entity_id,
    )
    if (
        route.from_place_id,
        route.to_place_id,
    ) != endpoints or route.transport != transport:
        return [
            traced(
                check(
                    subject,
                    "conflict",
                    "route_scope",
                    "路段起终点或交通方式与行程不一致：请按行程顺序，用前一项与本项的place证据ID"
                    "和当前交通方式重新estimate_routes该段",
                ),
                proposal,
                index,
            )
        ]
    times = f" dep={hhmm(route.departure)} pe={hhmm(previous.end)} ns={hhmm(item.start)}"
    if route.departure < previous.end:
        message = (
            f"路段出发({hhmm(route.departure)})早于前一项结束({hhmm(previous.end)})："
            f"请用{hhmm(previous.end)}作为出发时间重新estimate_routes该段"
        )
        return [
            traced(check(subject, "conflict", "route_departure", message), proposal, index, times)
        ]
    if route.departure > item.start:
        message = (
            f"路段出发({hhmm(route.departure)})晚于下一项开始({hhmm(item.start)})："
            f"请重新安排时间，或用不晚于{hhmm(item.start)}的出发时间重新估算"
        )
        return [
            traced(check(subject, "conflict", "route_departure", message), proposal, index, times)
        ]
    if route.minutes is None:
        message = (
            "路线查询失败或达到调用上限，无法确认耗时"
            if record.data_mode == "live"
            else "自制路段表未覆盖此路线"
        )
        return [check(subject, "unknown", "route_duration", message)]
    if route.departure + timedelta(minutes=route.minutes) > item.start:
        return [check(subject, "conflict", "route_gap", "两项之间的时间不足以完成估算路段")]
    if record.data_mode == "live":
        return [check(subject, "verified", "route_live", "Google路线估算耗时内，排程时间足够")]
    return [
        check(
            subject,
            "unknown",
            "route_estimate",
            "路线时长仅估算，排程已留足表中时间，仍非实时路线保证",
        )
    ]


def budget_checks(
    request: TravelRequest,
    proposal: ItineraryProposal,
    evidence: dict[UUID, EvidenceRecord],
    now: datetime,
    *,
    places: list[Place | None] | None = None,
) -> tuple[Decimal, Decimal, list[ValidationCheck]]:
    known, estimated = Decimal(0), Decimal(0)
    checks: list[ValidationCheck] = []
    # 纯换乘停靠已有路段费用口径。景点、未核实地点及其他活动仍有未核实费用。
    if places is None or any(
        place is None
        or place.category.strip().casefold() not in TRANSIT_STOPS
        or (item.note and item.note.strip())
        for item, place in zip(proposal.items, places, strict=True)
    ):
        checks.append(
            check(
                "budget",
                "unknown",
                "other_costs",
                "景点门票、餐饮等未获得完整费用证据，不能认定全程预算满足",
            )
        )
    relation = lodging_budget_relation(request)
    checks.append(
        check(
            "lodging_budget",
            "conflict"
            if relation.status == "conflict"
            else "verified"
            if relation.status == "within"
            else "unknown",
            "lodging_budget_" + relation.status,
            relation.message,
        )
    )
    if request.segments or proposal.hotel_stays:
        known, hotel_checks = stay_costs(request, proposal, evidence, now)
        checks.extend(hotel_checks)
    elif proposal.hotel_evidence_id:
        known, hotel_checks = hotel_cost(request, evidence[proposal.hotel_evidence_id], now)
        hotel_checks.extend(
            accepted_hotel_budget_checks(request, evidence[proposal.hotel_evidence_id])
        )
        checks.extend(hotel_checks)
    else:
        checks.append(check("hotel", "unknown", "hotel_missing", "未选择住宿报价，不猜测住宿费用"))
    for item in proposal.items:
        if item.route_evidence_id:
            record = evidence[item.route_evidence_id]
            if record.kind != "route":
                raise ValueError("路段引用必须是route证据")
            route = (
                RouteEstimate.model_validate(record.value) if record.status == "verified" else None
            )
            if route and route.fare is not None:
                estimated += route.fare
            elif route and route.minutes is not None and route.transport == "walk":
                pass  # 步行已有耗时估算，费用为0
            else:
                checks.append(
                    check("budget", "unknown", "route_fare", "路段缺全员费用估算，不能当作免费")
                )
    if request.budget is None:
        checks.append(check("budget", "unknown", "budget_missing", "预算尚未明确"))
    elif known > request.budget:
        checks.append(
            check(
                "budget",
                "conflict",
                "known_cost_over_budget",
                "仅已知住宿金额下界已超过整个旅行预算",
            )
        )
    elif known + estimated > request.budget:
        checks.append(
            check(
                "budget",
                "unknown",
                "estimated_cost_over_budget",
                "已知加估算成本超过预算，需要调整或核实估算",
            )
        )
    return known, estimated, checks


HOTEL_CONDITIONS_REASON = (
    "住宿报价与当前住宿条件不一致（日期/人数/房间/币种/城市变了），请重新search_hotel_offers"
)
HOTEL_EXPIRED_REASON = "住宿报价已过期，请重新search_hotel_offers"


def stay_costs(
    request: TravelRequest,
    proposal: ItineraryProposal,
    evidence: dict[UUID, EvidenceRecord],
    now: datetime,
) -> tuple[Decimal, list[ValidationCheck]]:
    """住宿只匹配完整有住宿城市段；范围冲突给修复反馈，不计错段成本。"""
    segments = tuple(s for s in trip_segments(request) if s.depart > s.arrive)
    stays = stays_of(proposal, request)
    checks: list[ValidationCheck] = []
    known = Decimal(0)
    for expected in segments:
        if not any((s.check_in, s.check_out) == (expected.arrive, expected.depart) for s in stays):
            skipped = request.lodging_skipped  # 用户选择先不选酒店：住宿成本未知，不是冲突
            checks.append(
                check(
                    "hotel:" + expected.arrive.isoformat(),
                    "unknown" if skipped else "conflict",
                    "hotel_stay_skipped" if skipped else "hotel_stay_missing",
                    f"{expected.city} {expected.arrive}—{expected.depart}的住宿尚未选择"
                    "（用户选择先排行程），住宿费用未知。"
                    if skipped
                    else f"缺少{expected.city} {expected.arrive}—{expected.depart}的住宿报价。",
                )
            )
    for index, stay in enumerate(stays):
        subject = "hotel:" + stay.check_in.isoformat()
        segment = next(
            (s for s in segments if (s.arrive, s.depart) == (stay.check_in, stay.check_out)), None
        )
        overlaps = any(
            stay.check_in < other.check_out and other.check_in < stay.check_out
            for other in stays[:index]
        )
        if segment is None or overlaps:
            checks.append(
                check(
                    subject,
                    "conflict",
                    "hotel_stay_scope",
                    "住宿段日期不匹配或相互重叠，请按城市段完整入住日期重新选择。",
                )
            )
            continue
        scoped = segment_request(request, segment)
        record = evidence[stay.hotel_evidence_id]
        if not record.applicable(scoped, now):
            checks.append(check(subject, "conflict", "hotel_stay_scope", HOTEL_CONDITIONS_REASON))
            continue
        try:
            cost, hotel_checks = hotel_cost(scoped, record, now)
        except ValueError as error:
            if str(error) != HOTEL_CONDITIONS_REASON:
                raise
            checks.append(check(subject, "conflict", "hotel_stay_scope", HOTEL_CONDITIONS_REASON))
            continue
        known += cost
        hotel_checks.extend(nightly_budget_checks(scoped, record))
        hotel_checks.extend(accepted_hotel_budget_checks(budget_scope(request, segment), record))
        checks.extend(entry.model_copy(update={"subject": subject}) for entry in hotel_checks)
    return known, checks


def nightly_budget_checks(request: TravelRequest, record: EvidenceRecord) -> list[ValidationCheck]:
    """仅已知完整总价与每晚同币种上限可比较；不把total预算改成每晚金额。"""
    lodging = request.lodging_budget
    if (
        lodging is None
        or request.lodging_budget_unlimited
        or lodging.basis != "per_room_night"
        or record.status != "verified"
    ):
        return []
    offer = HotelOffer.model_validate(record.value).model_copy(
        update={"display_details": record.display_details}
    )
    if exceeds_cap(offer, request) is True:
        return [
            check(
                "hotel",
                "unknown",
                "hotel_over_nightly_budget",
                "住宿报价超过每间房每晚预算上限，建议在此住宿段选择更低价报价。",
            )
        ]
    return []


def accepted_hotel_budget_checks(
    request: TravelRequest, record: EvidenceRecord
) -> list[ValidationCheck]:
    if record.status != "verified":
        return []
    offer = HotelOffer.model_validate(record.value).model_copy(
        update={"display_details": record.display_details}
    )
    scope = offer.budget_scope(request)
    upper, price = nightly_upper(scope), budget_price(offer, scope)
    status = exceeds_cap(offer, scope)
    if upper is not None and status is None:
        return [
            check(
                "hotel",
                "unknown",
                "hotel_budget_unverified",
                "缺少完整的同币种房价凭据，无法核实本段住宿预算。",
            )
        ]
    if upper is not None and status is True:
        # 旧快照均价已超只能给出至少超出的金额。
        legacy = price is None
        price = price if price is not None else nightly_price(offer)
        assert price is not None
        # 用户决定（2026-10-19）：超预算只提示，不阻止确认；预算放宽卡流程仍保留但不是前置条件。
        excess = price - upper
        percent = ((excess / upper) * 100).quantize(Decimal("0.1"))
        return [
            check(
                "hotel",
                "unknown",
                "hotel_over_budget_unaccepted",
                ("至少" if legacy else "")
                + f"超出原每间每晚预算 +{excess:,.0f} {offer.currency}（+{percent}%）；"
                "可直接确认，也可换成预算内报价。",
            )
        ]
    return []


def hotel_cost(
    request: TravelRequest, record: EvidenceRecord, now: datetime
) -> tuple[Decimal, list[ValidationCheck]]:
    if record.kind != "hotel_offer":
        raise ValueError("酒店引用必须是hotel_offer证据")
    if record.status == "unknown":
        return Decimal(0), [
            check("hotel", "unknown", "hotel_source", "住宿报价缺来源，不计为已知成本")
        ]
    offer = HotelOffer.model_validate(record.value)
    if str(offer.offer_id) != record.entity_id:
        raise ValueError("住宿报价与证据不一致")
    # 不绑定请求revision：预算/交通/兴趣等无关更新不应使报价失效；影响报价的条件逐字段比较。
    if record.conditions != evidence_conditions(
        request, "hotel_offer"
    ) or not offer.matches_evidence_conditions(record.conditions):
        raise ValueError(HOTEL_CONDITIONS_REASON)
    if not offer.quoted_at <= now < offer.expires_at:
        raise ValueError(HOTEL_EXPIRED_REASON)
    if offer.currency != request.currency:
        return Decimal(0), [check("hotel", "conflict", "currency", "住宿报价币种与当前条件不同")]
    if offer.total is None:
        known = (
            offer.base_amount + (offer.tax_amount or Decimal(0)) + (offer.fee_amount or Decimal(0))
        )
        return known, [
            check("hotel", "unknown", "hotel_total", "住宿缺税费，总价未知；已知金额只表示下界")
        ]
    return offer.total, [
        check("hotel", "verified", "hotel_total", "住宿报价包含税费，入住条件一致")
    ]
