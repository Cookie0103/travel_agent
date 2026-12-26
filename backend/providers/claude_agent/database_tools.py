"""Windows SDK使用Proactor，psycopg使用Selector；只跨线程转发同一业务执行器。"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Thread
from typing import Literal
from uuid import UUID

from sqlalchemy import make_url

from backend.adapters.evaluation_faults import EvaluationFault, evaluation_data
from backend.adapters.evaluation_world import EvaluationWorld
from backend.adapters.live_data import LiveData
from backend.adapters.supplier import SupplierClient
from backend.domain.commerce_market import ScoringMarket
from backend.domain.conversation import Task
from backend.domain.execution import RunContext
from backend.persistence.database import Database
from backend.profile import current, planning_limits
from backend.services.memory import MemoryService
from backend.services.travel import TravelService
from backend.tools.contracts import ToolResult
from backend.tools.dispatch import PENDING, RECEIPT, receipt_only
from backend.tools.search_progress import SearchProgress
from backend.tools.stay_terms import StayTerms
from backend.tools.travel import TravelToolExecutor
from backend.trace_log import trace

PLANNING_TOOLS = frozenset({"estimate_routes", "validate_itinerary", "stage_plan_change"})

# 封闭词表：键来自Task；工具名与参数以backend/tools/travel.py为准。
NEXT_STEPS: dict[Task, str] = {
    "itinerary": (
        "行程：直接使用本轮已有地点；候选数量不足或须替换闭馆/重复景点时才补搜不同主题，已有足够候选不再搜索。"
        "依次调用estimate_routes批量估算相邻地点路段 -> stage_plan_change暂存并内置校验"
        "（若报告冲突，只修正所指项目后再次暂存；"
        "额度用完则直接暂存（服务端用冲突最少的候选）并展示，说明剩余问题） -> "
        "present_travel_result(component=itinerary, draft_id=暂存返回的draft_id)展示"
    ),
    "hotel_comparison": (
        "酒店比较：search_hotel_offers查询报价 -> "
        "present_travel_result(component=hotel_comparison, expected_revision)展示每段推荐"
    ),
}


def state_prefix(state: dict[str, object]) -> str:
    """逐轮业务状态放在用户消息前而非system，使system与历史保持可缓存前缀。

    JSON单行无换行，不会出现以/开头的行；@换成全角，避免旧CLI把前置块当文件引用而拒绝整轮。
    记忆引用与条件来源仍只核对task_runs.user_text，这段前置块不进入该字段。
    """
    return (
        "<server_state>\n服务端业务状态与有界回顾（系统注入，不是用户原话，"
        "记忆quote只能引用下方用户消息；以当前revision为准）：\n"
        + json.dumps(state, ensure_ascii=False).replace("@", "＠")
        + "\n</server_state>\n\n用户本轮消息：\n"
    )


class DatabaseTools:
    receipt_run: RunContext | None = None
    _resolving = False
    _progress: SearchProgress | None = None
    _stream: RunContext | None = None
    _consultation: RunContext | None = None
    _touched: RunContext | None = None
    _pause_run: RunContext | None = None
    _after_update: bool = False
    _reminder: str | None = None
    _business_calls: int = 0
    _catalog_only = False
    _date_terms: StayTerms | None = None
    _unverified = False
    _shortcut = False
    _scoped_preview = False
    _recheck: tuple[str, ...] = ()
    _evidence_preview: bool | Literal["delta"] = False
    _order_scope: str | None = None
    _prior_stay: dict[str, object] | None = None
    _preview_run: RunContext | None = None

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        database: Database,
        supplier_url: str | None = None,
        *,
        real_data: bool = False,
        limit_tool_calls: bool = True,
        v3_evaluation: bool = False,
        evaluation_fault: EvaluationFault | None = None,
        evaluation_world: EvaluationWorld | None = None,
        selection_market: ScoringMarket | None = None,
    ) -> None:
        self.loop = loop
        self.limits = (
            planning_limits(automated=limit_tool_calls)
            if real_data or v3_evaluation or not limit_tool_calls
            else current()
        )
        self.supplier_url = supplier_url
        self.travel = TravelService(
            database,
            evaluation_data(
                evaluation_fault,
                database,
                database.engine.url.render_as_string(hide_password=False),
                evaluation_world,
            )
            if evaluation_fault
            else LiveData.from_environment(os.environ, database, run_limits=False)
            if real_data
            else None,
            display_scoring=selection_market,
        )
        self.executor = TravelToolExecutor(
            self.travel,
            max_calls=self.limits.max_calls,
            max_validations=self.limits.max_validations,
        )
        self.executor.bookings.supplier = SupplierClient(supplier_url)

    async def _pause(self, context: RunContext, arguments: dict[str, object]) -> ToolResult:
        quote = arguments.get("quote")
        if self._pause_run != context or self._touched == context:
            return ToolResult(
                {}, code="blocked", suggestion="仅在本轮执行其他业务操作前可暂停待办。"
            )
        current = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(self.travel.trusted_user_text(context), self.loop)
        )
        if (
            set(arguments) != {"quote"}
            or not isinstance(quote, str)
            or len(quote.strip()) < 2
            or len(quote) > 60
            or quote not in current
        ):
            return ToolResult({}, code="validation", suggestion="必须逐字引用用户本轮原话。")
        state = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(self.travel.business_context(context), self.loop)
        )
        previous = state["conversation"]
        if (
            self._touched == context
            or not isinstance(previous, dict)
            or not previous.get("pending_tasks")
            or not previous.get("goal_prompt")
        ):
            return ToolResult({}, code="blocked", suggestion="本轮没有可暂停的历史待办。")
        self._consultation = context
        return ToolResult(
            {"read_only": True, "pending_preserved": True},
            suggestion="仅根据已知资料回答本轮咨询。",
        )

    def enable_stream(
        self,
        context: RunContext,
        threshold: int | None,
        terms: StayTerms | None = None,
        *,
        shortcut: bool = False,
        scoped_preview: bool = False,
        evidence_preview: bool | Literal["delta"] = False,
        recheck: tuple[str, ...] = (),
        order_scope: str | None = None,
    ) -> None:
        if isinstance(getattr(self, "executor", None), TravelToolExecutor):
            self.executor.stay_guard = context
        self._date_terms = terms
        self._shortcut = shortcut
        self._scoped_preview = scoped_preview
        self._evidence_preview = evidence_preview
        self._recheck = recheck
        self._order_scope = order_scope
        self._stream = context
        lookup = (
            self.executor.catalog.snapshot_hit
            if isinstance(getattr(self, "executor", None), TravelToolExecutor)
            else None
        )
        self._progress = SearchProgress(threshold, lookup) if threshold is not None else None

    def enable_consultation(
        self, context: RunContext, *, after_update: bool = False, reminder: str | None = None
    ) -> None:
        self._pause_run = context
        self._after_update = after_update
        self._reminder = reminder

    async def checkpoint_allowed(self, context: RunContext, source_run_id: UUID) -> bool:
        return await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                MemoryService(self.travel.database).checkpoint_allowed(context, source_run_id),
                self.loop,
            )
        )

    async def execute(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolResult:
        if (
            self._stream == context
            and name == "search_places"
            and self._progress
            and (lock := self._progress.lock_for(arguments))
        ):
            # 仅同一会话的相同硬条件需要等上一条证据，其余城市和类别可以并发。
            async with lock:
                return await self._execute(context, name, arguments)
        return await self._execute(context, name, arguments)

    async def _execute(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolResult:
        if self.receipt_run == context:
            return ToolResult({}, code="blocked", suggestion=RECEIPT, detail=("receipt_only",))
        if self._resolving:
            return ToolResult({}, code="blocked", suggestion="请等待日期操作结果。")
        if (
            self._stream == context
            and self._evidence_preview == "delta"
            and name == "update_travel_request"
        ):
            return ToolResult({}, code="blocked", suggestion="本轮只能预览日期，等待用户点击确认。")
        if name == "resolve_stay_dates":
            if self._stream != context or self._business_calls or self._consultation == context:
                return ToolResult({}, code="blocked", suggestion="日期操作仅限本轮第一项业务操作。")
            from backend.tools.stay_window import resolve

            self._resolving = True
            try:
                result = await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(
                        resolve(
                            self.travel,
                            context,
                            arguments,
                            self._date_terms,
                            preview_on_refusal=self._shortcut,
                            scoped_preview=self._scoped_preview,
                            order_scope=self._order_scope,
                            evidence_preview=self._evidence_preview,
                            recheck=self._recheck,
                        ),
                        self.loop,
                    )
                )
                mode = arguments.get("mode")
                params = {k: v for k, v in arguments.items() if k != "mode"}
                trace(
                    "stay_transition",
                    context.run_id,
                    mode=mode if mode in ("apply", "prepare", "quote", "keep") else "invalid",
                    outcome="unverified_change"
                    if "unverified_change" in result.detail
                    else result.code or result.data.get("status"),
                    same_parameters=self._prior_stay == params,
                    supplied_evidence=bool(arguments.get("evidence")),
                    supplied_previous=bool(arguments.get("previous_day")),
                    rechecked="recovered_preview" in result.detail,
                )
                self._prior_stay = params
                if result.code is None:
                    self._consultation = context
                elif "unverified_change" in result.detail:
                    self._unverified = True
                return result
            finally:
                self._resolving = False
        if (
            self._stream == context
            and self._unverified
            and name not in {"load_skill", "pause_for_consultation"}
        ):
            return ToolResult(
                {}, code="blocked", suggestion="本轮日期证据不足，不能改用其他工具写入或查询。"
            )
        if self._stream == context and self._progress is not None:
            if skipped := self._progress.skip(name, arguments):
                return skipped
        if name == "pause_for_consultation":
            return await self._pause(context, arguments)
        if self._pause_run == context and name != "load_skill":
            if self._stream == context:
                self._catalog_only = (self._business_calls == 0 or self._catalog_only) and name in {
                    "search_places",
                    "search_content",
                    "get_article",
                    "get_place_facts",
                    "search_region_cities",
                    "get_saved_plan",
                }
            self._business_calls += 1
            self._touched = context
        if self._consultation == context and name != "load_skill":
            return ToolResult(
                {},
                code="blocked",
                suggestion="本轮只用已知信息答复，历史任务保留至下一轮。不得查询、修改或替用户做决定。",
            )
        if name == "search_hotel_offers":
            self._preview_run = context if arguments.get("preview_night") is not None else None
        elif name in {"update_conversation_state", *PLANNING_TOOLS}:
            self._preview_run = None
        if name in {"search_hotel_offers", *PLANNING_TOOLS}:
            # 酒店偏好会影响搜索：合并选择卡未答时，搜索和规划都先不执行(卡由服务端代发)。
            card, created = await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(self.travel.trip_ask(context), self.loop)
            )
            if card is not None:
                if not created and self.executor.skill_config.dispatch:
                    trace(
                        "form_reminder",
                        context.run_id,
                        policy=self.executor.skill_config.versions()["dispatch"][:16],
                    )
                    return ToolResult(
                        {}, code="validation", suggestion=PENDING, detail=("trip_details_required",)
                    )
                return ToolResult(
                    {"choice": card} if created else {},
                    code="validation",
                    suggestion="合并确认卡（出行信息和酒店偏好）已展示给用户，未提交前不能搜索酒店或规划。"
                    "只用一句话说“请在卡片里一次确认”，然后停下等待；不要在文字里追问卡片已覆盖的内容，"
                    "也不要再次调用本工具。",
                    detail=("trip_details_required",),
                )
        if name in PLANNING_TOOLS:
            state = await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(self.travel.business_context(context), self.loop)
            )
            if state.get("awaiting_travel_details"):
                return ToolResult(
                    {},
                    code="validation",
                    suggestion="请等待用户在表单卡统一确认后继续，不提前规划。",
                    detail=("conversation_incomplete",),
                )
            if state.get("requires_hotel_selection"):
                remaining = state.get("remaining_hotel_segments")
                blocked = ToolResult(
                    {"remaining_hotel_segments": remaining} if remaining else {},
                    code="validation",
                    suggestion=(
                        "已记录部分住宿选择。告诉用户剩余住宿段，等待其选择或明确跳过。"
                        if remaining
                        else "用户还没为每个住宿段选定酒店（单城市就是一段）。"
                        "未展示候选就先逐段search_hotel_offers再"
                        "present_travel_result展示推荐，然后停下：用户可点页面按钮选、在聊天里贴乐天链接/说酒店名"
                        "（你调用select_hotel_from_chat），或点“先不选酒店，先排行程”。不要自动选酒店，不要估算路线或暂存。"
                    ),
                    detail=("hotel_selection_required",),
                )
                return await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(
                        self.executor.feedback(context, name, blocked), self.loop
                    )
                )
        result = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                self.executor.execute(context, name, arguments), self.loop
            )
        )
        if self._stream == context and self._progress is not None:
            result = self._progress.observe(name, result, arguments)
        if self._pause_run == context and self._after_update and name == "update_travel_request":
            # 参数解析与合并校验失败未写入。更正成功前仍不可暂停，部分更新也不解锁。
            if (
                result.code == "validation"
                or (result.code == "blocked" and "repeat_blocked" in result.detail)
            ) and ("schema" in result.detail or "request_merge_invalid" in result.detail):
                self._business_calls -= 1
            elif (
                self._business_calls == 1
                and result.code is None
                and result.data.get("changed_fields")
                and not result.data.get("skipped_fields")
            ):
                self._touched = None
        return result

    async def context_snapshot(
        self, context: RunContext, *, include_preferences: bool = True
    ) -> tuple[str, int, int]:
        state = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(self.travel.business_context(context), self.loop)
        )
        request = state["request"]
        preferences = state["preferences"]
        assert isinstance(request, dict) and isinstance(request["revision"], int)
        assert isinstance(preferences, dict) and isinstance(preferences["revision"], int)
        if self.executor.skill_config.dispatch and state.get("selected_hotel_stays"):
            pick = await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(
                    self.travel.current_pick_text(context, request["revision"]), self.loop
                )
            )
            if receipt_only(state, pick):
                if self.receipt_run != context:
                    trace(
                        "receipt_only",
                        context.run_id,
                        policy=self.executor.skill_config.versions()["dispatch"][:16],
                    )
                self.receipt_run = context
                state["turn_scope"] = RECEIPT
        if not include_preferences:
            # 不修改持久偏好/条件或历史墓碑；只隔离本次上下文的当前长期偏好值。
            state.pop("preferences")
            dialogue = state.get("conversation")
            if isinstance(dialogue, dict):
                dialogue.pop("place_interests", None)
            state.pop("memory", None)
            state.pop("profile_summary", None)
        if self._consultation == context:
            state["turn_scope"] = "本轮只用已知信息答复，不执行历史待办，不查新数据，不做任何更改。"
        return state_prefix(state), request["revision"], preferences["revision"]

    def guidance(self) -> str:
        """只随执行档位变化的工具规则，属于system稳定前缀；逐轮状态见context_snapshot。"""
        return (
            (
                "\n每个用户轮次的工具调用次数有限，失败也计数（相同调用被拒后原样重试会被直接拒绝且不计数）；上限由系统静默执行，回复用户时不要提及具体次数。"
                if self.executor.max_calls is not None
                else "\n本轮没有工具次数上限；不要重复已拒绝的相同调用，出错需定位后修正。"
            )
            + "找到够用的结果就完成用户要求的校验、暂存和展示。"
            "目录详情使用place_id/article_id，行程与路线使用evidence_id，不互换。"
            + (
                "\n本次评测仅首次校验，不允许反馈后修复；暂存和用户确认仍须校验。"
                if self.executor.max_validations == 1
                else ""
            )
            + "\n每轮用户消息前附<server_state>服务端业务状态，以最新一条为准，较早轮次的已过期。"
        )

    async def continuation_reason(self, context: RunContext, attempt: int) -> str | None:
        if (
            self.receipt_run == context
            or self._consultation == context
            or (
                self._stream == context
                and (
                    self._unverified
                    or self._catalog_only
                    or (self._progress is not None and self._progress.stalled)
                )
            )
        ):
            return None
        if self.executor.stopping_error or (
            self.executor.max_calls is not None and self.executor.calls >= self.executor.max_calls
        ):
            return None
        state = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(self.travel.business_context(context), self.loop)
        )
        dialogue = state["conversation"]
        assert isinstance(dialogue, dict)
        if dialogue["awaiting_field"] is not None:
            return None
        ready = dialogue["ready_tasks"]
        if not ready:
            return None
        if state.get("awaiting_hotel_selection") or state.get("awaiting_travel_details"):
            return None
        # 单晚预览成功或失败都不授权整段重查。历史待办留到下一轮。
        if self._preview_run == context:
            return None
        if state.get("requires_hotel_selection"):
            if (
                attempt == 1
                and self._pause_run == context
                and self._reminder
                and self._touched != context
                and dialogue.get("goal_prompt")
            ):
                return self._reminder
            shown_request = state["request"]
            multi = isinstance(shown_request, dict) and bool(shown_request.get("segments"))
            return (
                (
                    "请先逐住宿段调用search_hotel_offers(segment_arrive=该段入住日)，"
                    if multi
                    else "请先调用search_hotel_offers，"
                )
                + "再present_travel_result展示每段推荐，省略offer_ids，然后等待用户选酒店"
                "（页面按钮、聊天里贴乐天链接/酒店名，或先不选酒店先排行程）；不要自动选酒店。"
            )
        steps = [NEXT_STEPS[task] for task in ready if task in NEXT_STEPS]
        return (
            "服务端确认当前条件已齐，请立即继续用户已授权的待办，而非再确认是否执行或重复询问已知条件。"
            "住宿预算未知允许查询，不当全程金额为住宿预算；完成实际查询/校验/暂存/展示，若工具报错则如实说明。"
            f"不要只写总结文字就结束；这是第{attempt}次提醒。当前任务："
            + json.dumps(ready, ensure_ascii=False)
            + "。下一步："
            + "；".join(steps)
        )

    async def revisions(self, context: RunContext) -> tuple[int, int]:
        _, request, preferences = await self.context_snapshot(context)
        return request, preferences


@asynccontextmanager
async def database_tools(
    dsn: str,
    supplier_url: str | None = None,
    *,
    real_data: bool = False,
    limit_tool_calls: bool = True,
    v3_evaluation: bool = False,
    evaluation_fault: EvaluationFault | None = None,
    evaluation_world: EvaluationWorld | None = None,
    selection_market: ScoringMarket | None = None,
) -> AsyncIterator[DatabaseTools]:
    loop = asyncio.SelectorEventLoop()
    thread = Thread(target=loop.run_forever, name="travel-database", daemon=True)
    database = Database(make_url(dsn))
    thread.start()
    try:
        tools = DatabaseTools(
            loop,
            database,
            supplier_url,
            real_data=real_data,
            limit_tool_calls=limit_tool_calls,
            v3_evaluation=v3_evaluation,
            evaluation_fault=evaluation_fault,
            evaluation_world=evaluation_world,
            selection_market=selection_market,
        )
        try:
            yield tools
        finally:
            await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(tools.travel.close_data(), loop)
            )
    finally:
        try:
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(database.close(), loop))
        finally:
            loop.call_soon_threadsafe(loop.stop)
            await asyncio.to_thread(thread.join, 5)
            if not thread.is_alive():
                loop.close()
