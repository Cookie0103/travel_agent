"""工作台的三个固定离线样例；只拼旅行工具输入，业务规则全部复用服务端。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from backend.agent.fixture_conditions import missing_question
from backend.agent.runtime import EventSink
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.opening_hours import SHANGHAI, TOKYO
from backend.domain.plans import PlanItem
from backend.domain.room_preferences import room_preferences_question
from backend.domain.travel_request import TravelRequest
from backend.services.common import ServiceError
from backend.tools.contracts import ToolExecutor, ToolResult
from backend.tools.execution import execute_observed
from backend.tools.travel import DEFINITIONS, TravelToolExecutor

type DemoCall = Callable[[str, dict[str, object]], Awaitable[ToolResult]]

COMMANDS = ("演示：比较酒店", "演示：生成行程", "演示：修改第二天下午", "演示：上海公园与晚餐")


async def demo_command(
    executor: ToolExecutor,
    context: RunContext,
    prompt: str,
    emit: EventSink,
    cancelled: asyncio.Event,
) -> RuntimeOutcome:
    if not isinstance(executor, TravelToolExecutor):
        return RuntimeOutcome(code="validation", reason="unsupported_demo")

    async def call(name: str, arguments: dict[str, object]) -> ToolResult:
        if cancelled.is_set():
            raise asyncio.CancelledError
        definition = next(item for item in DEFINITIONS if item.name == name)
        result = await execute_observed(
            executor, context, name, arguments, emit, definition=definition
        )
        if result.empty and not (prompt == COMMANDS[0] and name == "search_hotel_offers"):
            raise ServiceError(422, "unavailable", "演示工具没有可用数据，请检查条件或数据导入")
        if result.code:
            raise ServiceError(422, result.code, result.suggestion or "工具执行失败")
        return result

    try:
        request = await executor.travel.read_request(context)
        if prompt in COMMANDS[:2] and (
            request.hotel_requirements() or room_preferences_question(request)
        ):
            text = (
                missing_question(request)
                if request.hotel_requirements()
                else room_preferences_question(request)
            )
            assert text is not None
            emit(RuntimeEvent(context, "text", text=text))
            return RuntimeOutcome(text, str(uuid4()))
        if prompt in COMMANDS[:2] and request.city != "京都":
            text = f"已保留目的地{request.city}。离线酒店/行程样例仅覆盖京都；不会替换你的目的地。"
            emit(RuntimeEvent(context, "text", text=text))
            return RuntimeOutcome(text, str(uuid4()))
        if prompt == COMMANDS[0]:
            text = await compare_demo(call, request)
        elif prompt == "演示：先排景点":
            if request.city != "京都":
                raise ServiceError(422, "validation", "此离线景点草稿样例覆盖京都，请先确认目的地")
            text = await generate_demo(call, request, include_hotel=False)
        elif prompt == "演示：补酒店接驳":
            text = await attach_hotel_demo(call, executor, context, request)
        elif prompt == COMMANDS[1]:
            if request.segments and not (await executor.travel.business_context(context)).get(
                "selected_hotel_stays"
            ):
                raise ServiceError(422, "validation", "请先为各住宿段选齐酒店，再生成行程。")
            text = await generate_demo(call, request)
        elif prompt == "演示：指定日期重游":
            text = await revisit_demo(call, request)
        elif prompt == COMMANDS[3]:
            text = await shanghai_demo(call, request)
        elif prompt not in COMMANDS and "公园" in prompt and "室内" in prompt:
            text = await park_demo(call, executor, context, request, prompt)
        elif prompt not in COMMANDS:
            return RuntimeOutcome(code="validation", reason="unsupported_demo")
        else:
            text = await revise_demo(call, executor, context, request)
    except ServiceError as error:
        emit(RuntimeEvent(context, "text", text=str(error)))
        return RuntimeOutcome(text=str(error), code=error.code, reason="demo_failed")
    emit(RuntimeEvent(context, "text", text=text))
    return RuntimeOutcome(text, str(uuid4()))


async def compare_demo(call: DemoCall, request: TravelRequest) -> str:
    rows: list[dict[str, object]] = []
    arrivals: list[str | None] = [
        s.arrive.isoformat() for s in request.segments or () if s.depart > s.arrive
    ]
    for arrival in arrivals or [None]:
        offers = await call(
            "search_hotel_offers",
            {
                "expected_revision": request.revision,
                "limit": 6 if request.segments else 3,
                **({"segment_arrive": arrival} if arrival else {}),
            },
        )
        rows.extend(cast(list[dict[str, object]], offers.data["offers"]))
    if not rows:
        return (
            "没有找到符合当前条件的模拟酒店报价。请在对话中调整条件后重试；本轮没有进行价格比较。"
        )
    await call(
        "present_travel_result",
        {
            "component": "hotel_comparison",
            "expected_revision": request.revision,
            "offer_ids": [row["offer_id"] for row in rows],
        },
    )
    text = "离线脚本已比较模拟酒店。价格与结论由服务端计算，非实时库存。"
    return text


async def generate_demo(
    call: DemoCall, request: TravelRequest, *, include_hotel: bool = True
) -> str:
    if not request.start_date or not request.end_date:
        raise ServiceError(422, "validation", "请在对话里告诉我旅行的开始与结束日期")
    days = (request.end_date - request.start_date).days + 1
    split_example = bool(
        request.segments and all(s.city == "京都" for s in request.segments) and days == 6
    )
    if not split_example and not 2 <= days <= 3:
        raise ServiceError(422, "validation", "固定演示支持京都二至三日游，或京都换店五晚样例")
    place_ids = []
    entities = (
        "osm:way/57111281",  # 二条城
        "osm:way/554879249",  # 京都御所
        "osm:way/98115917",  # 金阁寺
        "osm:way/336641107",  # 清水寺
        "osm:way/98103477",  # 龙安寺
        "osm:way/619903245",  # 平安神宫
    )
    for entity in entities[: days * 2]:
        facts = await call("get_place_facts", {"entity_id": entity})
        place_ids.append(facts.evidence_ids[0])
    hotel: dict[str, object] = {}
    if include_hotel and not request.segments:
        offers = await call(
            "search_hotel_offers", {"expected_revision": request.revision, "limit": 1}
        )
        hotel["hotel_evidence_id"] = offers.evidence_ids[0]
    # 多段使用暂存入口的真实用户选择，保留各自原始报价引用。
    hours = (10,) if split_example else (10, 14)
    items: list[dict[str, object]] = []
    legs: list[dict[str, object]] = []
    for day in range(days):
        date = request.start_date + timedelta(days=day)
        start = datetime.combine(date, datetime.min.time(), TOKYO)
        first = day * len(hours)
        if len(hours) == 2:
            legs.append(
                {
                    "from_evidence_id": place_ids[first],
                    "to_evidence_id": place_ids[first + 1],
                    "departure": (start + timedelta(hours=11)).isoformat(),
                }
            )
        for index, hour in enumerate(hours):
            items.append(
                {
                    "place_evidence_id": place_ids[first + index],
                    "start": (start + timedelta(hours=hour)).isoformat(),
                    "end": (start + timedelta(hours=hour + 1)).isoformat(),
                }
            )
    if legs:
        routes = await call(
            "estimate_routes", {"expected_revision": request.revision, "legs": legs}
        )
        for index, record in enumerate(cast(list[dict[str, object]], routes.data["routes"])):
            items[index * 2 + 1]["route_evidence_id"] = record["evidence_id"]
    staged = await call(
        "stage_plan_change",
        {
            "change": {
                "kind": "initial",
                "proposal": {
                    "expected_revision": request.revision,
                    "items": items,
                    **hotel,
                },
            }
        },
    )
    await call(
        "present_travel_result",
        {"component": "itinerary", "draft_id": staged.data["draft_id"]},
    )
    return f"京都{days}天草稿已生成，每天{len(hours)}个景点。请检查行程与待核实费用。"


async def revise_demo(
    call: DemoCall, executor: TravelToolExecutor, context: RunContext, request: TravelRequest
) -> str:
    business = await executor.travel.business_context(context)
    pointer = business["saved_plan"]
    if not isinstance(pointer, dict):
        raise ServiceError(422, "validation", "请先确认一份正式行程")
    saved = await call("get_saved_plan", {"plan_id": pointer["plan_id"]})
    if saved.data.get("cards_truncated"):
        raise ServiceError(
            422, "validation", "固定演示不能从截断行程判定修改目标；请明确要改的行程项"
        )
    cards = cast(list[dict[str, object]], saved.data["cards"])
    if not request.start_date:
        raise ServiceError(422, "validation", "请先确认开始日期")
    second_day = request.start_date + timedelta(days=1)
    items = [
        PlanItem.model_validate(
            {key: value for key, value in card.items() if key in PlanItem.model_fields}
        )
        for card in cards
    ]
    candidates = [
        item
        for item in items
        if item.start.astimezone(TOKYO).date() == second_day
        and 12 <= item.start.astimezone(TOKYO).hour < 18
    ]
    if len(candidates) != 1:
        raise ServiceError(422, "validation", "固定演示需要第二天下午恰好一项；请明确要改的行程项")
    item = candidates[0]
    changed = item.proposed().model_copy(
        update={
            "start": item.start + timedelta(hours=1),
            "end": item.end + timedelta(hours=1),
        }
    )
    staged = await call(
        "stage_plan_change",
        {
            "change": {
                "kind": "patch",
                "plan_id": pointer["plan_id"],
                "patch": {
                    "base_version": saved.data["version"],
                    "expected_revision": request.revision,
                    "operations": [
                        {
                            "op": "update",
                            "item_id": str(item.item_id),
                            "item": changed.model_dump(mode="json"),
                        }
                    ],
                },
            }
        },
    )
    await call(
        "present_travel_result",
        {"component": "itinerary", "draft_id": staged.data["draft_id"]},
    )
    text = "离线脚本只将第二天下午顺延一小时。其余项目和酒店保留，正式版本等待再次确认。"
    return text


async def revisit_demo(call: DemoCall, request: TravelRequest) -> str:
    if request.city != "上海" or not request.start_date or not request.end_date:
        raise ServiceError(422, "validation", "请先确认上海行程的起止日期。")
    rule = next(
        (r for r in request.repeat_visits if r.place_name in {"迪士尼", "迪士尼园区"}), None
    )
    if not rule:
        raise ServiceError(422, "validation", "请说明希望哪几天各去一次迪士尼。")
    items: list[dict[str, object]] = []
    for day in sorted(rule.dates):
        found = await call(
            "search_places",
            {"city": "上海", "query": rule.place_name, "visit_date": day.isoformat()},
        )
        matches = [
            row
            for row in cast(list[dict[str, object]], found.data["places"])
            if row.get("place_id") == "synthetic:shanghai/disney-park"
        ]
        if len(matches) != 1:
            raise ServiceError(422, "validation", f"{day} 未找到符合当日条件的迪士尼样例。")
        begin = datetime.combine(day, datetime.min.time(), SHANGHAI) + timedelta(hours=10)
        items.append(
            {
                "place_evidence_id": matches[0]["evidence_id"],
                "start": begin.isoformat(),
                "end": (begin + timedelta(hours=4)).isoformat(),
            }
        )
    staged = await call(
        "stage_plan_change",
        {
            "change": {
                "kind": "initial",
                "proposal": {"expected_revision": request.revision, "items": items},
            }
        },
    )
    if not staged.data.get("presented"):
        await call(
            "present_travel_result", {"component": "itinerary", "draft_id": staged.data["draft_id"]}
        )
    reply = "已在模拟草稿中按指定日期各安排一次迪士尼。"
    if "第一晚住园区酒店" in request.hard_constraints:
        reply += "第一晚住园区酒店已单独记为住宿要求，草稿暂未选定酒店，仍需核对首晚报价。"
    return reply


async def shanghai_demo(call: DemoCall, request: TravelRequest) -> str:
    if (
        request.city != "上海"
        or not request.start_date
        or not request.end_date
        or request.start_date >= request.end_date
        or request.transport != "walk"
    ):
        raise ServiceError(
            422, "validation", "上海样例需要已确认的上海两天或以上行程和步行交通方式。"
        )
    day = request.start_date
    tomorrow = day + timedelta(days=1)
    items: list[dict[str, object]] = []
    for key, when, start, end in (
        ("jingan-gallery", day, 10, 11),
        ("huangpu-stop", tomorrow, 10, 11),
        ("huangpu-park", tomorrow, 15, 17),
        ("huangpu-dinner", tomorrow, 18, 19),
    ):
        fact = await call("get_place_facts", {"entity_id": "synthetic:shanghai/" + key})
        local = datetime.combine(when, datetime.min.time(), SHANGHAI)
        items.append(
            {
                "place_evidence_id": fact.evidence_ids[0],
                "start": (local + timedelta(hours=start)).isoformat(),
                "end": (local + timedelta(hours=end)).isoformat(),
            }
        )
    legs = [
        {
            "from_evidence_id": items[i - 1]["place_evidence_id"],
            "to_evidence_id": items[i]["place_evidence_id"],
            "departure": items[i - 1]["end"],
        }
        for i in (2, 3)
    ]
    routes = await call("estimate_routes", {"expected_revision": request.revision, "legs": legs})
    for index, ref in enumerate(routes.evidence_ids, 2):
        items[index]["route_evidence_id"] = ref
    staged = await call(
        "stage_plan_change",
        {
            "change": {
                "kind": "initial",
                "proposal": {"expected_revision": request.revision, "items": items},
            }
        },
    )
    if not staged.data.get("presented"):
        await call(
            "present_travel_result", {"component": "itinerary", "draft_id": staged.data["draft_id"]}
        )
    return "上海模拟草稿已展示，第二天下午去公园，18:00 在原定餐厅用餐。"


async def park_demo(
    call: DemoCall,
    executor: TravelToolExecutor,
    context: RunContext,
    request: TravelRequest,
    prompt: str,
) -> str:
    business = await executor.travel.business_context(context)
    pointer = business.get("visible_draft_id")
    if not pointer:
        return "请先打开要修改的草稿预览，再告诉我想替换哪一项。"
    draft = await executor.plans.get_draft(
        context.user_id, UUID(str(pointer)), session_id=context.session_id
    )
    cards = cast(list[dict[str, object]], draft["cards"])
    items = tuple(
        PlanItem.model_validate({k: v for k, v in c.items() if k in PlanItem.model_fields})
        for c in cards
    )
    target = await executor.planning.unique_park(context, request, items, prompt)
    if target is None:
        return "请确认要修改哪一天、哪个时段的公园。"
    old = next(i for i in items if i.item_id == target)
    if old.locked:
        return "请先解锁这个公园，再尝试替换。"
    candidates = await call(
        "search_places",
        {
            "city": request.city,
            "indoor": True,
            "category": "museum",
            "visit_date": old.start.date().isoformat(),
            "limit": 3,
        },
    )
    staged = await call(
        "stage_plan_change",
        {
            "change": {
                "kind": "replace_draft_item",
                "draft_id": pointer,
                "base_version": draft["base_version"],
                "expected_revision": request.revision,
                "item_id": str(target),
                "place_evidence_id": candidates.evidence_ids[0],
            }
        },
    )
    if not staged.data.get("presented"):
        await call(
            "present_travel_result", {"component": "itinerary", "draft_id": staged.data["draft_id"]}
        )
    validation = staged.data.get("validation")
    if isinstance(validation, dict) and validation.get("status") == "conflict":
        return "已展示替换后的草稿。请查看冲突提醒，原餐厅和用餐时刻已保留。"
    return "已展示替换后的室内场馆与相邻路线，其他活动和原定时刻保留。请查看后再确认保存。"


async def attach_hotel_demo(
    call: DemoCall, executor: TravelToolExecutor, context: RunContext, request: TravelRequest
) -> str:
    business = await executor.travel.business_context(context)
    visible, saved = business.get("visible_draft_id"), business.get("saved_plan")
    change: dict[str, object]
    if visible:
        draft = await executor.plans.get_draft(
            context.user_id, UUID(str(visible)), session_id=context.session_id
        )
        change = {
            "kind": "attach_selected_stays",
            "draft_id": visible,
            "base_version": draft["base_version"],
            "expected_revision": request.revision,
        }
    elif isinstance(saved, dict) and (selected := business.get("selected_hotel_stays")):
        assert isinstance(selected, list)
        lodging = (
            {"hotel_stays": selected}
            if request.segments
            else {"hotel_evidence_id": selected[0]["hotel_evidence_id"]}
        )
        change = {
            "kind": "patch",
            "plan_id": saved["plan_id"],
            "patch": {
                "base_version": saved["version"],
                "expected_revision": request.revision,
                "operations": [],
                **lodging,
            },
        }
    else:
        return "请打开原行程预览，并选好要补入的酒店。"
    staged = await call("stage_plan_change", {"change": change})
    if not staged.data.get("presented"):
        await call(
            "present_travel_result", {"component": "itinerary", "draft_id": staged.data["draft_id"]}
        )
    return (
        "已把所选酒店补入草稿，原活动和中途路线已保留。"
        "住宿接驳列在预览中，缺少路线的路段标为待核实。"
    )
