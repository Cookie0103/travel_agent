"""默认离线演示：固定脚本调用真实业务工具，不把脚本冒充模型自主规划。"""

import asyncio
import re
from datetime import timedelta
from uuid import uuid4

from backend.agent.demo import demo_command
from backend.agent.fixture_articles import article_reply
from backend.agent.fixture_conditions import (
    ambiguous_expression,
    fixture_patch,
    missing_question,
    number,
    unsupported_trip_currency,
)
from backend.agent.runtime import EventSink
from backend.domain.conversation import Task
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeIdentity, RuntimeOutcome
from backend.domain.itinerary_revision import limited_edit_target
from backend.domain.travel_request import TravelRequest
from backend.tools.contracts import ToolExecutor
from backend.tools.execution import execute_observed
from backend.tools.fencing import unfence
from backend.tools.grounding import DISTRICT_DATE_QUESTION, clarified_districts
from backend.tools.search import DEFINITIONS
from backend.tools.travel import DEFINITIONS as TRAVEL_DEFINITIONS
from backend.tools.travel import TravelToolExecutor


class FixtureRuntime:
    identity = RuntimeIdentity("fake", "fixture-demo", "none", "none")

    def __init__(self, executor: ToolExecutor) -> None:
        self.executor = executor

    async def execute(
        self,
        context: RunContext,
        prompt: str,
        sdk_session_id: str | None,
        emit: EventSink,
        cancelled: asyncio.Event,
    ) -> RuntimeOutcome:
        if prompt.startswith("演示：") or (
            "室内" in prompt and "公园" in prompt and limited_edit_target(prompt)
        ):
            return await demo_command(self.executor, context, prompt, emit, cancelled)
        if isinstance(self.executor, TravelToolExecutor):
            view = await self.executor.travel.get_request_view(context)
            request: TravelRequest = view
            if (
                not request.start_date
                and re.search(r"第.+天(?:我(?:想|要)?)?(?:去|逛|游览)(?:静安|黄浦)", prompt)
                and not re.search(r"[日号]\s*(?:落地|抵达)\s*上海", prompt)
            ):
                text = DISTRICT_DATE_QUESTION
                emit(RuntimeEvent(context, "text", text=text))
                return RuntimeOutcome(text, sdk_session_id or str(uuid4()))
            protect_hard = view.field_sources.get("hard_constraints") == "user_form"
            business = await self.executor.travel.business_context(context)
            if cancelled.is_set():
                return RuntimeOutcome(code="cancelled", reason="cancelled")
            article = await article_reply(
                self.executor, context, prompt, business.get("recent_dialogue"), emit
            )
            if article is not None:
                emit(RuntimeEvent(context, "text", text=article))
                return RuntimeOutcome(article, sdk_session_id or str(uuid4()))
            if re.search(r"先不选酒店[，,、 ]*先排(?:行程|景点)|先排景点[，,、 ]*后补酒店", prompt):
                return await demo_command(self.executor, context, "演示：先排景点", emit, cancelled)
            if (
                "酒店" in prompt
                and ("接驳" in prompt or "补进" in prompt or "补上" in prompt)
                or "已确认各住宿段酒店" in prompt
                and (business.get("visible_draft_id") or business.get("saved_plan"))
            ):
                return await demo_command(
                    self.executor, context, "演示：补酒店接驳", emit, cancelled
                )
            if (
                request.segments
                and business.get("selected_hotel_stays")
                and re.search(r"按(?:这些|已选).*规划|统一规划", prompt)
            ):
                return await demo_command(self.executor, context, "演示：生成行程", emit, cancelled)
            conversation = business["conversation"]
            assert isinstance(conversation, dict)
            pending = conversation["pending_tasks"]
            assert isinstance(pending, list)
            task: Task | None = "itinerary" if "itinerary" in pending else None
            awaiting = conversation.get("awaiting_field")
            if unsupported_trip_currency(prompt):
                text = (
                    "全程预算目前只支持日元，离线演示未更新任何条件。"
                    "请明确日元金额；住宿预算可保留原币种，不换汇。"
                )
                emit(RuntimeEvent(context, "text", text=text))
                return RuntimeOutcome(text, sdk_session_id or str(uuid4()))
            if ambiguous_expression(prompt):
                text = (
                    "这句包含假设、否定或尚未确定的条件，离线演示未更新任何条件。"
                    "请明确说出要保存的新值，或继续提问。"
                )
                emit(RuntimeEvent(context, "text", text=text))
                return RuntimeOutcome(text, sdk_session_id or str(uuid4()))
            dialogue = business.get("recent_dialogue")
            previous = dialogue[-1]["assistant"] if isinstance(dialogue, list) and dialogue else ""
            patch = fixture_patch(
                clarified_districts(prompt, dialogue),
                request,
                self.executor.travel.travel_today(),
                protect_hard_constraints=protect_hard,
                awaiting_field=awaiting if isinstance(awaiting, str) else None,
                previous_question=previous,
            )
            if patch["set"] or patch["clear"]:
                if cancelled.is_set():
                    return RuntimeOutcome(code="cancelled", reason="cancelled")
                definition = next(
                    d for d in TRAVEL_DEFINITIONS if d.name == "update_travel_request"
                )
                result = await execute_observed(
                    self.executor,
                    context,
                    "update_travel_request",
                    patch,
                    emit,
                    definition=definition,
                )
                request = await self.executor.travel.read_request(context)
                if result.code:
                    text = "离线演示未更新条件，请确认本次信息：" + (
                        result.suggestion or "条件格式无效。"
                    )
                else:
                    message = result.data.get("message")
                    text = "离线演示：有限表达提取，不调用模型。\n" + (
                        message if isinstance(message, str) else ""
                    )
                    explicit_fields = patch["explicit_fields"]
                    if (
                        protect_hard
                        and isinstance(explicit_fields, list)
                        and "hard_constraints" in explicit_fields
                    ):
                        text += "\n手动房型中未明确改动的项已保留。"
                    relation = result.data.get("budget_relation")
                    if isinstance(relation, dict) and relation.get("status") == "conflict":
                        text += "\n" + str(relation["message"])
                    else:
                        text += "\n" + missing_question(request, task=task)
                text = unfence(text)  # 围栏只保护模型；用户可见回复去掉标签
                emit(RuntimeEvent(context, "text", text=text))
                return RuntimeOutcome(text, sdk_session_id or str(uuid4()))
            # 查询样例可用明确城市；其他未识别表达追问，不注入京都默认值。
            if not re.search(r"室内|雨|景点|攻略|文章|查询|推荐", prompt):
                text = "离线演示未识别本次新条件。" + missing_question(request, task=task)
                emit(RuntimeEvent(context, "text", text=text))
                return RuntimeOutcome(text, sdk_session_id or str(uuid4()))
            city_match = re.search(r"札幌|京都|东京|東京|大阪|名古屋|福冈|横滨", prompt)
            city = city_match[0].replace("東京", "东京") if city_match else request.city
            if not city:
                text = "离线演示仅识别有限旅行表达。" + missing_question(request, task=task)
                emit(RuntimeEvent(context, "text", text=text))
                return RuntimeOutcome(text, sdk_session_id or str(uuid4()))
        else:
            city = "东京" if "东京" in prompt or "tokyo" in prompt.casefold() else "京都"
        indoor = "室内" in prompt or "雨" in prompt
        rows: list[str] = ["离线演示：固定调用景点和攻略工具，不代表模型自主规划。"]
        for name, collection in (("search_places", "places"), ("search_content", "articles")):
            if cancelled.is_set():
                return RuntimeOutcome(code="cancelled", reason="cancelled")
            arguments: dict[str, object] = {
                "city": city,
                "query": "室内" if indoor else "",
                "limit": 3,
            }
            if (
                name == "search_places"
                and isinstance(self.executor, TravelToolExecutor)
                and request.day_districts
            ):
                ordinal = re.search(r"第([一二三四五六七八九]|[1-9])天", prompt)
                if not ordinal or request.start_date is None:
                    reply = "想查第几天的景点？我会按当天约定的行政区核对候选。"
                    emit(RuntimeEvent(context, "text", text=reply))
                    return RuntimeOutcome(reply, sdk_session_id or str(uuid4()))
                day = request.start_date + timedelta(days=number(ordinal[1]) - 1)
                arguments.update(visit_date=day.isoformat(), query="")
            if name == "search_places" and indoor:
                arguments["indoor"] = True
            definition = next(item for item in DEFINITIONS if item.name == name)
            result = await execute_observed(
                self.executor, context, name, arguments, emit, definition=definition
            )
            if result.code:
                return RuntimeOutcome(code=result.code, reason="tool_failed")
            items = result.data.get(collection)
            if not isinstance(items, list):
                return RuntimeOutcome(code="provider_error", reason="invalid_tool_result")
            if not items:
                category = "景点" if collection == "places" else "攻略文章"
                rows.append(f"{city}：没有匹配的{category}数据。")
            if name == "search_places" and "visit_date" in arguments:
                rows.extend(result.warnings)
            label_mode = (
                "人工测试集"
                if result.data_mode in ("synthetic", "fixture")
                else "历史快照，非实时事实"
            )
            for item in items:
                if isinstance(item, dict):
                    label = item.get("name", item.get("title", ""))
                    source = item.get("source")
                    ref = (
                        source.get("source_ref")
                        if isinstance(source, dict)
                        else item.get("source_ref")
                    )
                    rows.append(f"- {label}（来源：{ref}；{label_mode}）")
        text = "\n".join(rows)
        emit(RuntimeEvent(context, "text", text=text))
        return RuntimeOutcome(text, sdk_session_id or str(uuid4()))
