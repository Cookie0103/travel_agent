"""共用的工具事件转换；SDK和离线演示走同一业务入口，不负责选择或调度工具。"""

import json
import re
import time
from contextvars import ContextVar
from dataclasses import replace
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError

from backend.agent.runtime import EventSink
from backend.domain.execution import (
    STAGE_CALL,
    BusinessResult,
    RunContext,
    RuntimeEvent,
    tool_reason,
)
from backend.domain.external_data import external_explanation
from backend.domain.hotel_recovery import HotelSearchDiagnostics
from backend.domain.rakuten_links import RAKUTEN_SEARCH_URL
from backend.domain.tool_facts import argument_facts
from backend.domain.travel_request import HOTEL_FIELD_LABELS
from backend.tools.contracts import COMMITTED_NOTE, ToolDefinition, ToolExecutor, ToolResult
from backend.tools.hotel_followup import AUTOMATIC, execute_followup
from backend.trace_log import trace

_CALLS: dict[UUID, int] = {}  # 仅用于TRACE的调用序号，按run计数


def _chars(result: ToolResult) -> int:
    try:
        return len(json.dumps(result.payload(), ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return -1


# 本运行已由服务端自动展示的草稿；模型随后重复调用展示工具时不再发第二张行程卡。
_AUTO_SHOWN: dict[UUID, set[str]] = {}
# 仅在服务端发起的这一次展示调用中有效，不进入 MCP 工具参数或模型上下文。
AUTO_PRESENTATION: ContextVar[tuple[RunContext, str, ToolResult] | None] = ContextVar(
    "auto_presentation", default=None
)


def stage_result(result: ToolResult) -> BusinessResult | None:
    if result.code:
        # 重复被拒的调用保留原始标签(repeat_blocked之后)，业务结果仍给出原因。
        reason = next(
            (v for v in result.detail if v in {"plan_exists", "patch_invalid", "repair_limit"}),
            "other",
        )
        return TypeAdapter(BusinessResult).validate_python(
            {"kind": "stage_failed", "code": result.code, "reason": reason}
        )
    report = result.data.get("validation")
    if not isinstance(report, dict):
        return None
    try:
        return TypeAdapter(BusinessResult).validate_python(
            {
                "kind": "draft_staged",
                "draft_id": result.data.get("draft_id"),
                "plan_id": result.data.get("plan_id"),
                "validation_status": report.get("status"),
            }
        )
    except ValidationError:
        return None


def empty_hotel_payload(result: ToolResult) -> dict[str, object]:
    """仅投影可信类别；不回显异常/参数/任意建议，不进行酒店比较。"""
    reasons = {
        None: "没有找到符合当前条件的酒店报价；请在对话中调整条件后重试。",
        "validation": "查询条件或参数尚不完整；请在对话中补充或核对。",
        "blocked": "报价不存在、不属于当前旅行或操作不被允许；请重新查询。",
        "unavailable": "酒店查询服务暂不可用；请稍后重试。",
        "timeout": "酒店查询超时；请稍后重试。",
        "rate_limited": "酒店查询请求受限；请稍后重试。",
        "provider_error": "酒店数据服务返回错误；请稍后重试。",
        "conflict": "旅行条件或引用已变化；请核对当前条件后重新查询。",
        "cancelled": "酒店查询已取消；需要时可重新查询。",
    }
    reason = reasons[result.code]
    if result.external is not None:
        reason = "酒店查询未完成：" + external_explanation(result.external)
    if result.code == "conflict" and "lodging_budget_conflict" in result.detail:
        reason = "住宿预算下限超过全程预算，暂不能比较酒店。请在对话中确认以哪个为准。"
    missing = [
        label for field, label in HOTEL_FIELD_LABELS.items() if f"missing:{field}" in result.detail
    ]
    if result.code == "validation" and missing:
        reason = "酒店查询缺少必要条件，请在对话中补充。缺少：" + "、".join(missing)
    if result.code == "validation" and "hotel_search_location_required" in result.detail:
        reason = (
            "目的地范围较大，请在对话中提供具体住宿城市或地点；"
            "已记录的日期、人数和房型无需重复填写。"
        )
    return {
        **result.payload(include_skills=False),
        "data": {
            "component": "hotel_comparison",
            "cards": [],
            "comparison": {
                "budget_relation": None,
                "comparable": False,
                "lowest_offer_ids": [],
                "scope": "本轮没有可展示的酒店报价，未进行价格比较。",
                "reasons": [reason],
                **({"search_url": RAKUTEN_SEARCH_URL} if result.code is None else {}),
            },
        },
        "evidence_ids": [],
        "warnings": [],
        "error": {"code": result.code, "suggestion": reason} if result.code else None,
    }


async def execute_observed(
    executor: ToolExecutor,
    context: RunContext,
    name: str,
    arguments: dict[str, object],
    emit: EventSink,
    *,
    definition: ToolDefinition | None = None,
) -> ToolResult:
    call_id = uuid4()
    properties = definition.schema.get("properties", {}) if definition else {}
    known = properties.keys() if isinstance(properties, dict) else ()
    # 不变量：未知参数名也可能包含私密全文；仅导出服务端schema中已知字段。
    keys = tuple(sorted(key for key in arguments if key in known))
    safe_name = definition.name if definition and definition.name == name else "unregistered"
    start_event = RuntimeEvent(
        context,
        "tool_started",
        tool_name=safe_name,
        tool_call_id=call_id,
        argument_keys=keys,
        arguments=argument_facts(safe_name, arguments),
    )
    emit(start_event)
    if len(_CALLS) > 256:
        _CALLS.clear()
    index = _CALLS[context.run_id] = _CALLS.get(context.run_id, 0) + 1
    trace("tool_start", context.run_id, name=safe_name, call_index=index)
    started, error_class = time.monotonic(), None
    token = (
        STAGE_CALL.set((context, call_id, start_event.occurred_at))
        if safe_name == "stage_plan_change"
        else None
    )
    try:
        result = await executor.execute(context, name, arguments)
    except Exception as error:
        error_class = type(error).__name__
        result = ToolResult({}, code="unavailable")
    finally:
        if token is not None:
            STAGE_CALL.reset(token)
    trace(
        "tool_end",
        context.run_id,
        name=safe_name,
        call_index=index,
        code=result.code,
        elapsed_ms=round((time.monotonic() - started) * 1000),
        result_chars=_chars(result),
        timed_out=result.code == "timeout",
        limit_s=definition.timeout_seconds if definition else None,
        error_class=error_class,
        detail=list(result.detail) if result.detail else None,
        external=result.external.model_dump(mode="json") if result.external else None,
    )
    revision = result.data.get("request_revision")
    skill_hash = (
        result.data.get("version") if safe_name == "load_skill" and not result.code else None
    )
    diagnosis = None
    if isinstance((raw_diagnosis := result.data.get("relaxation")), dict):
        try:
            diagnosis = HotelSearchDiagnostics.model_validate(raw_diagnosis)
        except ValidationError:
            pass
    emit(
        RuntimeEvent(
            context,
            "tool_finished",
            tool_name=safe_name,
            tool_call_id=call_id,
            code=result.code,
            reason=tool_reason(result.code, result.detail),
            result_empty=result.empty,
            skill_hash=skill_hash
            if isinstance(skill_hash, str) and re.fullmatch(r"[0-9a-f]{64}", skill_hash)
            else None,
            attached_skills=tuple(usage for usage, _ in result.attached_skills),
            repair_round=(result.repair_round or 0)
            if safe_name in {"validate_itinerary", "stage_plan_change"}
            else None,
            request_revision=revision
            if isinstance(revision, int) and not isinstance(revision, bool)
            else None,
            evidence_ids=result.evidence_ids,
            business_result=stage_result(result) if safe_name == "stage_plan_change" else None,
            external=result.external,
            data_mode=result.data_mode,
            relaxation_cause=diagnosis.cause if diagnosis else None,
            relaxation_tier=diagnosis.tier if diagnosis else None,
            choice_card=TypeAdapter(Literal["shown", "none", "declined"]).validate_python(
                result.data["choice_card"]
            )
            if "choice_card" in result.data
            else None,
        )
    )
    payload = None
    if (
        safe_name == "resolve_stay_dates"
        and result.code is None
        and result.data.get("status") == "needs_confirmation"
        and result.data.get("component") == "stay_preview"
    ):
        payload = result.payload(include_skills=False)
    # 服务端新建的卡：聊天选酒店的归段确认卡、闸门代发的合并选择卡。
    if (
        (safe_name == "select_hotel_from_chat" and result.code is None)
        or "trip_details_required" in result.detail
    ) and isinstance((new_card := result.data.get("choice")), dict):
        emit(
            RuntimeEvent(
                context,
                "presentation",
                tool_name=name,
                tool_call_id=call_id,
                presentation={"status": "ok", "data": {"component": "choice", **new_card}},
            )
        )
    # 单晚预览没有可选卡，错误或空结果也不覆盖页面已有的整段酒店列表。
    preview = safe_name == "search_hotel_offers" and arguments.get("preview_night") is not None
    if safe_name == "search_hotel_offers" and not preview and result.code is None:
        budget_choice = result.data.get("choice")
        if isinstance(budget_choice, dict):
            emit(
                RuntimeEvent(
                    context,
                    "presentation",
                    tool_name=name,
                    tool_call_id=call_id,
                    presentation={"status": "ok", "data": {"component": "choice", **budget_choice}},
                )
            )
        presentation_diagnosis = result.data.get("relaxation")
        if isinstance(presentation_diagnosis, dict) and result.empty:
            payload = {
                **result.payload(include_skills=False),
                "data": {
                    "component": "hotel_comparison",
                    "cards": result.data.get("offers", []),
                    "relaxation": presentation_diagnosis,
                    "comparison": {
                        "comparable": not result.empty,
                        "lowest_offer_ids": [],
                        "scope": "已核对的住宿报价；预算放宽须确认",
                        "budget_relation": None,
                        "reasons": [presentation_diagnosis.get("message", "")],
                        "search_url": RAKUTEN_SEARCH_URL,
                    },
                },
            }
    already_shown = safe_name == "present_travel_result" and arguments.get(
        "draft_id"
    ) in _AUTO_SHOWN.get(context.run_id, ())
    if (
        safe_name == "present_travel_result"
        and arguments.get("component") == "hotel_comparison"
        and not result.code
        and not result.empty
        and result.evidence_ids
    ):
        panel = f"hotel:{arguments.get('expected_revision')}:" + ",".join(result.evidence_ids)
        already_shown = panel in _AUTO_SHOWN.get(context.run_id, ())
        if AUTOMATIC.get() is not None:
            if len(_AUTO_SHOWN) > 256:
                _AUTO_SHOWN.clear()
            _AUTO_SHOWN.setdefault(context.run_id, set()).add(panel)
    if (
        safe_name in {"present_travel_result", "present_form"}
        and result.code is None
        and not already_shown
    ):
        payload = result.payload(include_skills=False)
    elif (
        safe_name == "update_conversation_state"
        and result.code is None
        and isinstance((choice := result.data.get("choice")), dict)
    ):
        payload = {"status": "ok", "data": {"component": "choice", **choice}}
    elif (
        payload is None
        and not (result.external and result.external.provisional)
        and (
            (
                safe_name in {"search_hotel_offers", "refresh_hotel_offer"}
                and not preview
                and (result.empty or result.code is not None)
            )
            or (
                safe_name == "present_travel_result"
                and arguments.get("component") == "hotel_comparison"
                and AUTOMATIC.get() is None
                and result.code is not None
            )
        )
    ):
        payload = empty_hotel_payload(result)
    if payload is not None:
        emit(
            RuntimeEvent(
                context,
                "presentation",
                tool_name=name,
                tool_call_id=call_id,
                presentation=payload,
                commerce_receipt=result.commerce_receipt,
            )
        )
    if safe_name == "search_hotel_offers" and result.hotel_followup is not None:
        return await execute_followup(executor, context, result, emit)
    shown = await auto_present(executor, context, safe_name, result)
    if shown is not None and isinstance(updated := shown.data.get("validation"), dict):
        feedback = {"status": updated["status"]} if COMMITTED_NOTE in result.warnings else updated
        result = replace(result, data={**result.data, "validation": feedback})
    if shown is not None and shown.code is not None:
        result = replace(
            result, data={**result.data, "presentation_issue": shown.suggestion or shown.code}
        )
    elif shown is not None:
        if len(_AUTO_SHOWN) > 256:
            _AUTO_SHOWN.clear()
        _AUTO_SHOWN.setdefault(context.run_id, set()).add(str(result.data["draft_id"]))
        emit(
            RuntimeEvent(
                context,
                "presentation",
                tool_name="present_travel_result",
                tool_call_id=uuid4(),
                presentation=shown.payload(include_skills=False),
            )
        )
        result = replace(
            result,
            data={
                **result.data,
                "presented": "草稿已由服务端展示，不要再调用present_travel_result，直接回复用户",
            },
        )
    # 草稿之后的偏好记忆确认卡(服务端合并生成)：与草稿同一轮展示，页面一次确认。
    if (
        safe_name == "stage_plan_change"
        and result.code is None
        and isinstance(memory_cards := result.data.get("memory_choices"), list)
    ):
        for card in memory_cards:
            if isinstance(card, dict):
                emit(
                    RuntimeEvent(
                        context,
                        "presentation",
                        tool_name=name,
                        tool_call_id=call_id,
                        presentation={"status": "ok", "data": {"component": "choice", **card}},
                    )
                )
    return result


async def auto_present(
    executor: ToolExecutor, context: RunContext, name: str, staged: ToolResult
) -> ToolResult | None:
    """暂存成功且无硬冲突时由服务端展示草稿，省去模型再调一次展示工具；冲突草稿仍由模型决定如何说明。"""
    report = staged.data.get("validation")
    draft_id = staged.data.get("draft_id")
    if (
        name != "stage_plan_change"
        or staged.code is not None
        or not isinstance(report, dict)
        or report.get("status") == "conflict"
        or not isinstance(draft_id, str)
        or (staged.staged_validation is not None and staged.staged_validation.context != context)
    ):
        return None
    token = AUTO_PRESENTATION.set((context, draft_id, staged))
    try:
        shown = await executor.execute(
            context, "present_travel_result", {"component": "itinerary", "draft_id": draft_id}
        )
    finally:
        AUTO_PRESENTATION.reset(token)
    return shown
