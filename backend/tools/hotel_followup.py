"""隔离候选。仅衔接已确认的整段查询和原展示工具，卡片选择仍由用户发起。"""

import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import ValidationError

from backend.agent.runtime import EventSink
from backend.domain.execution import RunContext
from backend.domain.hotel_recovery import HotelSearchDiagnostics
from backend.domain.hotel_requirements import quote_meets_requirements
from backend.services.common import ServiceError
from backend.services.views import RequestView
from backend.tools.contracts import ToolExecutor, ToolResult
from backend.trace_log import trace

if TYPE_CHECKING:
    from backend.tools.travel import HotelCandidatePool


@dataclass(frozen=True)
class Program:
    policy: Literal["manual", "first", "full"]


@dataclass(frozen=True)
class Followup:
    context: RunContext
    revision: int
    arrival: date
    quotes: frozenset[tuple[UUID, UUID]]
    version: str = ""


AUTOMATIC: ContextVar[Followup | None] = ContextVar("hotel_followup", default=None)
_GUARD = re.compile(
    r"不要|先不|别|不用|不想|不查|不看|不住|无需|取消|暂缓|暂时不|不需要|不展示|"
    r"查一晚|某一晚|只查.{0,8}晚|参考价|仅供|先问|问问|报价就行|只看价格|"
    r"是否|能否|哪里|多少钱|价目|指定|看这|查这|上次|重展|套餐|[？?]|假如|如果|假设|只咨询|不选|已[经]?订|已[经]?定|跳过|[「」“”]"
)


def _ready(state: dict[str, object]) -> bool:
    if any(
        state.get(k)
        for k in (
            "awaiting_travel_details",
            "awaiting_hotel_selection",
            "remaining_hotel_segments",
            "selected_hotel_stays",
            "lodging_skipped",
            "saved_plan",
            "pending_draft",
            "bookings",
            "bookings_truncated",
        )
    ):
        return False
    dialogue = state.get("conversation")
    if not isinstance(dialogue, dict):
        return False
    goal = dialogue.get("goal_prompt")
    ready = dialogue.get("ready_tasks")
    return (
        isinstance(goal, str)
        and bool(re.search(r"酒店|旅馆|住宿|民宿|行程|安排|规划", goal))
        and not _GUARD.search(goal)
        and dialogue.get("goal_prompt_truncated") is False
        and dialogue.get("missing_fields") == []
        and dialogue.get("awaiting_field") is None
        and isinstance(ready, list)
        and ready == dialogue.get("pending_tasks")
        and (
            "hotel_comparison" in ready
            or ("itinerary" in ready and state.get("requires_hotel_selection") is True)
        )
    )


def _quotes(result: ToolResult, request: RequestView) -> frozenset[tuple[UUID, UUID]]:
    offers = result.data.get("offers")
    if not isinstance(offers, list) or len(offers) != len(result.evidence_ids):
        return frozenset()
    pairs = set()
    for offer, expected in zip(offers, result.evidence_ids, strict=True):
        if not isinstance(offer, dict) or offer.get("evidence_id") != expected:
            return frozenset()
        price = Decimal(str(offer.get("total")))
        if (
            not price.is_finite()
            or price <= 0
            or offer.get("currency") != request.currency
            or not offer.get("room_type")
            or any(
                offer.get(k)
                for k in (
                    "budget_excess",
                    "qualification_unknown",
                    "room_preference_mismatch",
                    "lodging_exceeds_trip_budget",
                    "lodging_exceeds_lodging_budget",
                )
            )
            or quote_meets_requirements(
                request, str(offer["room_type"]), offer.get("breakfast"), offer.get("refundable")
            )
            is not True
        ):
            return frozenset()
        pairs.add((UUID(str(offer.get("offer_id"))), UUID(expected)))
    if len(pairs) != len(offers) or len(set(result.evidence_ids)) != len(offers):
        return frozenset()
    return frozenset(pairs)


def plan(
    program: Program,
    context: RunContext,
    arguments: dict[str, object],
    result: ToolResult,
    state: dict[str, object],
    *,
    confirmed: bool,
    first: bool,
    version: str = "",
) -> Followup | None:
    """只处理普通完整搜索。不能凭模型传入的任意 ID、单晚价格或历史待办推定授权。"""
    revision = arguments.get("expected_revision")
    if (
        not confirmed
        or program.policy not in ("first", "full")
        or (program.policy == "first" and not first)
        or set(arguments) != {"expected_revision"}
        or type(revision) is not int
        or result.code is not None
        or result.empty
        or result.segmented
        or result.data.get("choice_card") != "none"
        or result.data.get("choice")
        or (result.external is not None and result.external.kind is not None)
        or not _ready(state)
    ):
        return None
    try:
        request = RequestView.model_validate(state.get("request"))
        diagnosis = HotelSearchDiagnostics.model_validate(result.data.get("relaxation"))
        quotes = _quotes(result, request)
    except (InvalidOperation, ValidationError, ValueError):
        return None
    if (
        not quotes
        or request.revision != revision
        or request.segments
        or request.hotel_requirements()
        or not request.start_date
        or diagnosis.tier is not None
        or diagnosis.declined
        or diagnosis.skipped is not None
        or diagnosis.applied_upper is not None
    ):
        return None
    return Followup(context, revision, request.start_date, quotes, version)


def require_pool(
    context: RunContext, revision: int, pools: dict[date, "HotelCandidatePool"]
) -> None:
    """工具锁重入后再比对，防止查询到展示之间同版本的另一批报价抢先覆盖。"""
    follow = AUTOMATIC.get()
    if follow is None:
        return
    pool = pools.get(follow.arrival)
    if (
        follow.context != context
        or follow.revision != revision
        or len(pools) != 1
        or pool is None
        or not pool.full_search
        or frozenset(pool.quotes.items()) != follow.quotes
    ):
        raise ServiceError(409, "conflict", "当前报价已变化，请核实之后重新展示。")


async def execute_followup(
    executor: ToolExecutor,
    context: RunContext,
    result: ToolResult,
    emit: EventSink,
) -> ToolResult:
    # 复用同一工具注册、调用上限、归属校验、版本、计分及完整的展示事件。
    from backend.tools.execution import execute_observed
    from backend.tools.travel import DEFINITIONS, quote_brief

    follow = result.hotel_followup
    if not follow or context != follow.context or AUTOMATIC.get() is not None:
        return result
    token = AUTOMATIC.set(follow)
    try:
        shown = await execute_observed(
            executor,
            context,
            "present_travel_result",
            {"component": "hotel_comparison", "expected_revision": follow.revision},
            emit,
            definition=next(d for d in DEFINITIONS if d.name == "present_travel_result"),
        )
    finally:
        AUTOMATIC.reset(token)
    result = replace(result, hotel_followup=None)
    cards = shown.data.get("cards")
    if shown.code or shown.empty or not isinstance(cards, list) or not cards:
        return result
    if follow.version:
        trace("followup_shown", context.run_id, policy=follow.version)
    return replace(
        result,
        model_data={
            "presented": "已展示酒店比较，请等待用户选择，不要重复展示或代选。",
            "offers": [quote_brief(c) for c in cards if isinstance(c, dict)],
            "choice_card": "none",
        },
    )
