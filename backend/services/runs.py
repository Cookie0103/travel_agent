"""单进程消息执行用例：去重/取消/事件落库；模型编排仍只调用现有Agent与SDK。"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from backend.adapters.hotel_trace import HotelObservation
from backend.adapters.tracing import TraceMetadata, current_trace_id, write_trace
from backend.agent.fixture_runtime import FixtureRuntime
from backend.agent.runtime import Agent, Runtime
from backend.domain.choices import ChoicePick, ChoiceSelection
from backend.domain.execution import (
    BusinessResult,
    RunContext,
    RuntimeEvent,
    RuntimeIdentity,
    RuntimeOutcome,
    event_metadata,
    scrub_internal_ids,
    upstream_error_text,
)
from backend.domain.external_data import external_explanation
from backend.domain.hotel_flow import HotelClicks
from backend.domain.itinerary import HotelStay
from backend.domain.travel_request import tokyo_today
from backend.persistence import operations, runs, sessions
from backend.persistence import travel as requests
from backend.persistence.database import Database
from backend.persistence.models import ChoiceCardRow, TaskRunRow
from backend.profile import current, planning_limits, profile_name
from backend.providers.claude_agent.application import ForegroundSlots, GuardedRuntime
from backend.services.choices import ChoiceService, owned_card, selected_option, selection_prompt
from backend.services.common import ServiceError, database_error_details, transaction
from backend.services.hotel_commerce import DisplayScoring, product_scoring
from backend.services.hotel_selection import skip_hotels, write_picks
from backend.services.hotel_shortlist import selection_diagnostic
from backend.services.hotels import validate_hotel_selection
from backend.services.memory_extractor import Extraction, MemoryExtractor
from backend.services.rate_limit import RateLimited
from backend.services.travel import TravelService, request_from_row, require_revision
from backend.tools.contracts import ToolExecutor
from backend.tools.travel import TravelToolExecutor
from backend.trace_log import trace

LOGGER = logging.getLogger(__name__)
RUN_TIMEOUT: float | None = None  # 测试可覆盖；默认取 profile
EXTRACTIONS_KEPT = 64


class MessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    client_message_id: UUID
    resume_run_id: UUID | None = Field(
        default=None,
        description="仅复用本人同一会话中断任务的有效公开攻略查询。新消息独立授权，不重放旧指令。",
    )
    text: str = Field(min_length=1, max_length=4000)
    mode: Literal["offline", "deepseek", "claude"] = "offline"
    expected_revision: int | None = Field(default=None, strict=True, ge=0)
    hotel_stays: tuple[HotelStay, ...] | None = Field(default=None, min_length=1, max_length=6)
    hotel_clicks: HotelClicks | None = None
    selection: ChoiceSelection | None = None
    # 用户选择“先不选酒店，先排行程”：服务端记录当前住宿段集合已跳过，解除选酒店闸门。
    skip_hotels: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def valid_selection(self) -> "MessageInput":
        if self.resume_run_id and self.expected_revision is not None:
            raise ValueError("继续查询不可同时提交选择")
        if self.hotel_clicks is not None and (
            not self.hotel_stays
            or not set(self.hotel_clicks.evidence_ids).issubset(
                stay.hotel_evidence_id for stay in self.hotel_stays
            )
        ):
            raise ValueError("酒店点击必须属于本次提交的住宿选择")
        if self.hotel_stays is not None and self.selection is not None:
            raise ValueError("酒店选择与选择卡不得混填")
        if self.skip_hotels and (self.hotel_stays is not None or self.selection is not None):
            raise ValueError("跳过酒店不能与酒店选择或选择卡混填")
        if (self.hotel_stays is None and self.selection is None and not self.skip_hotels) != (
            self.expected_revision is None
        ):
            raise ValueError("酒店选择必须同时提供条件版本与完整住宿段")
        return self

    def selected_prompt(self) -> str:
        if self.skip_hotels:
            return (
                self.text + "\n用户选择先不选酒店，先排行程（服务端已记录）。规划时不带酒店，"
                "住宿费用按未知处理并在回复里说明；不要再要求用户选酒店。"
            )
        if self.hotel_stays is None:
            return self.text
        return (
            self.text
            + f"\n已确认各住宿段酒店（条件版本{self.expected_revision}）：\n"
            + "\n".join(
                f"{stay.check_in}→{stay.check_out} evidence_id={stay.hotel_evidence_id}"
                for stay in sorted(self.hotel_stays, key=lambda stay: stay.check_in)
            )
        )


@dataclass(frozen=True)
class RunView:
    run_id: UUID
    session_id: UUID
    status: str
    mode: str
    answer: str
    error_code: str | None
    last_sequence: int
    created_at: datetime
    presentations: tuple[dict[str, object], ...] = ()
    business_result: BusinessResult | None = None
    stale_refs: int | None = None
    answer_truncated: bool | None = None
    # 本轮结束后的异步记忆抽取仍在进行；完成后确认卡作为本轮展示事件追加。
    memory_pending: bool | None = None


def view(row: TaskRunRow | None) -> RunView:
    if row is None:
        raise ServiceError(404, "blocked", "执行不存在")
    return RunView(
        row.id,
        row.session_id,
        row.status,
        row.mode,
        row.answer,
        row.error_code,
        row.last_sequence,
        row.created_at,
    )


async def recorded_view(db: AsyncSession, row: TaskRunRow | None) -> RunView:
    result = view(row)
    assert row is not None
    stale, truncated = await runs.answer_metadata(db, row)
    return replace(
        result,
        presentations=await runs.presentations(db, row.id),
        business_result=await runs.business_result(db, row),
        stale_refs=stale,
        answer_truncated=truncated,
    )


class RunService:
    def __init__(
        self,
        database: Database,
        *,
        live_enabled: bool = False,
        foreground: ForegroundSlots | None = None,
        limit_tool_calls: bool = False,
        runtime_factory: Callable[[ToolExecutor], Runtime] | None = None,
        hotel_receipt: Callable[[RunContext], Awaitable[str | None]] | None = None,
        trace_directory: Path | None = None,
        trace_cloud: bool = False,
        display_scoring: DisplayScoring | None = None,
        memory_extractor: MemoryExtractor | None = None,
        travel_today: Callable[[], date] = tokyo_today,
    ) -> None:
        self.database, self.live_enabled = database, live_enabled
        self.limit_tool_calls = limit_tool_calls
        self.memory_extractor = memory_extractor
        self.travel_today = travel_today
        self.runtime_factory = runtime_factory
        self.hotel_receipt = hotel_receipt
        self.foreground = foreground
        if live_enabled and runtime_factory is None and foreground is None:
            self.foreground = ForegroundSlots.from_environment(Path(__file__).resolve().parents[2])
        self.display_scoring = display_scoring
        self.trace_cloud = trace_cloud
        self.trace_directory = (
            trace_directory or Path(__file__).resolve().parents[2] / ".cache" / "api-traces"
        )
        self.tasks: dict[UUID, asyncio.Task[None]] = {}
        self.cancelled: dict[UUID, asyncio.Event] = {}
        self.persistence_failures: dict[UUID, RunContext] = {}
        self.recovery_pending = False
        self.recovery_lock = asyncio.Lock()
        # 异步记忆抽取：按run跟踪，同会话串行，避免两轮抽取交错提议。
        self.extractions: dict[UUID, asyncio.Task[Extraction]] = {}
        self.extraction_pending: set[UUID] = set()
        self.extraction_slot = asyncio.Semaphore(1)
        self.extraction_locks: WeakValueDictionary[UUID, asyncio.Lock] = WeakValueDictionary()

    async def _settle(self, db: AsyncSession, context: RunContext) -> None:
        """启动恢复与在线恢复共用：锁会话后把仍在运行的旧执行裁决为终态。"""
        await sessions.get_session(db, context.user_id, context.session_id, lock=True)
        await runs.recover(db, context)

    async def initialize(self, *, only_pending: bool = False) -> None:
        """单API进程启动：释放中断执行，不自动重复任何付费或预订操作。"""
        async with self.recovery_lock:
            if only_pending and not self.recovery_pending:
                return
            if self.tasks:
                raise RuntimeError("只能在接受消息前恢复旧执行")
            self.recovery_pending = True
            try:
                async with transaction(self.database) as db:
                    for row in await runs.interrupted(db):
                        await self._settle(db, RunContext(row.user_id, row.session_id, row.id))
            except ServiceError as error:
                if error.code != "unavailable":
                    raise
                LOGGER.warning("TaskRun recovery waiting for database")
                return
            self.recovery_pending = False

    async def _recover_failed(self) -> None:
        """在线恢复：落库失败的执行仅单独核对；库未恢复则保持待恢复标记并报503。"""
        async with self.recovery_lock:
            pending = dict(self.persistence_failures)
            try:
                async with transaction(self.database) as db:
                    for context in pending.values():
                        await self._settle(db, context)
            except ServiceError as error:
                if error.code != "unavailable":
                    raise
                raise ServiceError(503, "unavailable", "执行记录写入失败，需要恢复核对") from error
            for run_id in pending:
                self.persistence_failures.pop(run_id, None)

    async def _require_recovery(self) -> None:
        if self.recovery_pending:
            await self.initialize(only_pending=True)
            if self.recovery_pending:
                raise ServiceError(503, "unavailable", "数据库恢复核对尚未完成")
        if self.persistence_failures:
            await self._recover_failed()

    async def submit(self, user_id: UUID, session_id: UUID, message: MessageInput) -> RunView:
        await self._require_recovery()
        context = RunContext(user_id, session_id)
        try:
            return await self._submit(context, message)
        except BaseException:
            # 包括事务回滚、卡片验证失败及请求取消，未移交执行线程的名额在这里收回。
            if self.foreground is not None:
                self.foreground.release(context)
            raise

    async def _submit(self, context: RunContext, message: MessageInput) -> RunView:
        user_id, session_id = context.user_id, context.session_id
        prompt = message.selected_prompt()
        # 仅补记无法从历史提示还原的业务参数，不把继续执行的引用交给模型。
        options: dict[str, object] = {}
        if message.resume_run_id:
            options["resume_run_id"] = str(message.resume_run_id)
        if message.skip_hotels:
            options["skip_revision"] = message.expected_revision
        if message.mode != "offline" and not self.live_enabled:
            raise ServiceError(403, "blocked", "API真实模型模式未启用")
        async with transaction(self.database) as db:
            if await sessions.get_session(db, user_id, session_id, lock=True) is None:
                raise ServiceError(404, "blocked", "会话不存在")
            picks: list[tuple[ChoiceCardRow, ChoicePick]] = []
            if message.selection is not None:
                for pick in (message.selection, *message.selection.also):
                    picks.append((await owned_card(db, user_id, session_id, pick.choice_id), pick))
                if len(picks) > 1 and (
                    len({row.id for row, _ in picks}) != len(picks)
                    or any(row.kind != "memory_confirm" for row, _ in picks)
                ):
                    raise ServiceError(422, "validation", "一次只能统一提交不同的记忆确认卡")
                prompt += "".join(
                    "\n"
                    + selection_prompt(row, selected_option(row, pick.option_id), message.selection)
                    for row, pick in picks
                )
            previous = await runs.by_message(db, session_id, message.client_message_id)
            if previous is not None:
                choice_mismatch = any(
                    row.answered_run_id != previous.id
                    or row.expected_revision != message.expected_revision
                    or row.answered_option_id != pick.option_id
                    for row, pick in picks
                )
                prior_options = await operations.result(
                    db, session_id, operations.MESSAGE_OPTIONS, str(previous.id)
                )
                # 历史跳过酒店消息只记录了拼接后的提示，重发沿用旧逻辑。
                if prior_options is None and message.skip_hotels:
                    prior_options = options
                if (
                    (previous.prompt, previous.mode) != (prompt, message.mode)
                    or choice_mismatch
                    or (previous.user_text is not None and previous.user_text != message.text)
                    or (prior_options or {}) != options
                ):
                    raise ServiceError(409, "conflict", "同一消息ID不能对应不同内容或模式")
                return await self._read_view(db, previous)
            if message.resume_run_id:
                prior = await runs.owned(db, user_id, message.resume_run_id)
                if prior is None or prior.session_id != session_id:
                    raise ServiceError(404, "blocked", "执行不存在")
                if prior.status != "partial" or prior.mode != message.mode:
                    raise ServiceError(409, "conflict", "只能关联同模式的中断执行")
            if await runs.active(db, session_id):
                raise ServiceError(409, "conflict", "此会话已有执行，请先等待或取消")
            if message.mode != "offline" and self.foreground is not None:
                reason = self.foreground.acquire(context)
                if reason:
                    trace(
                        "foreground_rejected",
                        context.run_id,
                        reason=reason,
                        active=self.foreground.active,
                        capacity=self.foreground.capacity,
                    )
                    if reason == "user_busy":
                        raise RateLimited(2, reason)
                    raise ServiceError(503, "unavailable", "当前繁忙，请稍后重试本条消息", reason)
            request_row = None
            if message.hotel_stays is not None or message.skip_hotels:
                check_context = RunContext(user_id, session_id)
                request_row = await requests.owned_request(db, check_context)
                request = request_from_row(request_row)
                assert message.expected_revision is not None
                require_revision(request, message.expected_revision)
                assert request_row is not None
                if message.skip_hotels:
                    skip_hotels(request_row, request)
                    request_row = None
                else:
                    assert message.hotel_stays is not None
                    await validate_hotel_selection(db, check_context, request, message.hotel_stays)
            row = await runs.create(
                db,
                user_id,
                session_id,
                message.client_message_id,
                prompt,
                message.mode,
                user_text=message.text,
                run_id=context.run_id,
                trace_id=current_trace_id(),
            )
            if options:
                operations.save(db, session_id, operations.MESSAGE_OPTIONS, str(row.id), options)
            for row_choice, pick in picks:
                assert message.expected_revision is not None and message.selection is not None
                await ChoiceService(TravelService(self.database, today=self.travel_today)).accept(
                    db,
                    RunContext(user_id, session_id, row.id),
                    row_choice,
                    message.selection
                    if pick is message.selection
                    else ChoiceSelection(choice_id=pick.choice_id, option_id=pick.option_id),
                    message.expected_revision,
                )
            if request_row is not None:
                assert message.hotel_stays is not None
                write_picks(
                    request_row,
                    request_from_row(request_row),
                    message.hotel_stays,
                    "button",
                    row.id,
                    clicks=message.hotel_clicks,
                )
            result = view(row)
        trace(
            "run_submitted",
            result.run_id,
            mode=message.mode,
            provider={"claude": "anthropic", "deepseek": "deepseek"}.get(message.mode, "offline"),
            profile=profile_name(),
        )
        self.cancelled[result.run_id] = asyncio.Event()
        self.tasks[result.run_id] = asyncio.create_task(
            self._execute(context, message.model_copy(update={"text": prompt}))
        )

        def ensure_released(task: asyncio.Task[None]) -> None:
            # create_task 后首步前被取消，协程内部的 finally 根本不会运行。
            if self.tasks.get(context.run_id) is task:
                self.tasks.pop(context.run_id)
                self.cancelled.pop(context.run_id, None)
                self.persistence_failures[context.run_id] = context
                if self.foreground is not None:
                    self.foreground.release(context)

        self.tasks[result.run_id].add_done_callback(ensure_released)
        return result

    async def get(self, user_id: UUID, run_id: UUID) -> RunView:
        await self._require_recovery()
        async with transaction(self.database) as db:
            return await self._read_view(db, await runs.owned(db, user_id, run_id))

    async def _read_view(self, db: AsyncSession, row: TaskRunRow | None) -> RunView:
        # 抽取可能在读取卡片之后、读取业务结果期间提交。允许一次额外补读，不能漏卡。
        pending = row is not None and row.id in self.extraction_pending
        result = await recorded_view(db, row)
        if pending or result.run_id in self.extraction_pending:
            return replace(result, memory_pending=True)
        return result

    async def memory_settled(self, run_id: UUID) -> Extraction | None:
        """等待该轮异步记忆抽取结束(评测/测试用)；没有抽取任务返回None。"""
        task = self.extractions.get(run_id)
        if task is None:
            return None
        return await asyncio.shield(task)

    def _start_extraction(self, context: RunContext) -> None:
        assert self.memory_extractor is not None
        task = asyncio.create_task(self._extract(context, self.memory_extractor))
        self.extractions[context.run_id] = task

        def done(_: asyncio.Task[Extraction]) -> None:
            self.extraction_pending.discard(context.run_id)
            # 已完成的结果留给memory_settled读取；只保留最近一批，避免常驻进程无限增长。
            for run_id in [k for k, t in self.extractions.items() if t.done()][:-EXTRACTIONS_KEPT]:
                self.extractions.pop(run_id)

        task.add_done_callback(done)

    async def _extract(self, context: RunContext, extractor: MemoryExtractor) -> Extraction:
        """失败只记日志：记忆抽取不能改变本轮终态或阻塞下一轮。"""
        lock = self.extraction_locks.setdefault(context.session_id, asyncio.Lock())
        try:
            async with lock, self.extraction_slot:
                result = await extractor.extract(context)
                if result.events:
                    async with transaction(self.database) as db:
                        for event in result.events:
                            await runs.append_event(db, event_metadata(event))
                trace(
                    "memory_extracted",
                    context.run_id,
                    proposed=result.proposed,
                    deferred=result.deferred,
                    invalid=result.invalid,
                    skipped=result.skipped,
                )
                return result
        except Exception as error:
            kind, sqlstate = database_error_details(error)
            LOGGER.warning(
                "memory extraction failed: %s error=%s sqlstate=%s", context.run_id, kind, sqlstate
            )
            return Extraction(skipped="failed")

    async def progress(self, user_id: UUID, run_id: UUID) -> tuple[bool, int]:
        """SSE轮询用的轻量查询：只读一行，返回(是否仍在运行, 最新事件序号)。"""
        await self._require_recovery()
        async with transaction(self.database) as db:
            row = await runs.owned(db, user_id, run_id)
            result = view(row)
            return result.status in runs.ACTIVE, result.last_sequence

    async def events(self, user_id: UUID, run_id: UUID, after: int) -> list[dict[str, object]]:
        await self._require_recovery()
        if after < 0:
            raise ServiceError(422, "validation", "事件游标不能为负")
        async with transaction(self.database) as db:
            view(await runs.owned(db, user_id, run_id))
            return [
                {"sequence": row.sequence, **row.payload}
                for row in await runs.events(db, run_id, after)
            ]

    async def cancel(self, user_id: UUID, run_id: UUID) -> RunView:
        await self._require_recovery()
        async with transaction(self.database) as db:
            row = await runs.owned(db, user_id, run_id, lock=True)
            result = view(row)
            if result.status not in runs.ACTIVE:
                return await self._read_view(db, row)
            if run_id not in self.cancelled:
                raise ServiceError(409, "conflict", "原执行进程已退出，需要恢复核对")
            assert row is not None
            row.status = "cancelling"
            self.cancelled[run_id].set()
            return await self._read_view(db, row)

    def _runtime(self, mode: str, executor: ToolExecutor) -> Runtime:
        if self.runtime_factory is not None:
            return self.runtime_factory(executor)
        if mode == "offline":
            return FixtureRuntime(executor)
        return GuardedRuntime(
            Path(__file__).resolve().parents[2],
            self.database.engine.url.render_as_string(hide_password=False),
            provider="anthropic" if mode == "claude" else "deepseek",
            real_data=True,
            foreground=self.foreground,
            limit_tool_calls=self.limit_tool_calls,
        )

    async def _persist_events(
        self,
        context: RunContext,
        queue: asyncio.Queue[RuntimeEvent | None],
        *,
        transient: bool = False,
    ) -> None:
        while (event := await queue.get()) is not None:
            try:
                async with transaction(self.database) as db:
                    stored = event_metadata(event) if transient else event
                    payload = stored.presentation
                    data = payload.get("data") if payload is not None else None
                    if (
                        stored.kind == "presentation"
                        and payload is not None
                        and isinstance(data, dict)
                        and data.get("component") == "hotel_comparison"
                    ):
                        summary = stored.commerce_receipt
                        if summary is None:
                            # 搜索为空或出错会直接发空卡；非空旧事件只按其版本仍匹配的条件补计。
                            request = request_from_row(await requests.read_request(db, context))
                            try:
                                scoring = self.display_scoring or product_scoring()
                                summary = scoring.summarize(payload, request)
                            except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
                                summary = {
                                    "scope": "display",
                                    "status": "unavailable",
                                    "total_jpy": None,
                                    "reasons": ["scoring_unavailable"],
                                }
                            selection = selection_diagnostic(
                                str(summary["parameter_version"])
                                if summary.get("parameter_version")
                                else None
                            )
                            selection["reason"] = (
                                "presentation_error"
                                if payload.get("status") == "error"
                                else "empty"
                                if not data.get("cards")
                                else "selection_not_recorded"
                            )
                            summary["selection"] = selection
                        await runs.append_event(db, stored, commerce_score=summary)
                    else:
                        await runs.append_event(db, stored)
            except Exception:
                self.cancelled[context.run_id].set()
                raise

    async def _execute(self, context: RunContext, message: MessageInput) -> None:
        queue: asyncio.Queue[RuntimeEvent | None] = asyncio.Queue()
        transient = message.mode != "offline" and self.runtime_factory is None
        consumer = asyncio.create_task(self._persist_events(context, queue, transient=transient))
        outcome = RuntimeOutcome(code="provider_error", reason="execution_failed")
        identity: RuntimeIdentity | None = None
        runtime: Runtime | None = None
        started = time.monotonic()
        limit = RUN_TIMEOUT or current().run_timeout

        def expired() -> None:
            trace(
                "timeout_fired",
                context.run_id,
                layer="run",
                limit_s=limit,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )

        def emit(event: RuntimeEvent) -> None:
            # 终态由finish和状态原子落库，避免SSE先看到完成、数据库却仍在运行。
            if event.kind not in {"completed", "failed", "cancelled"}:
                queue.put_nowait(
                    event_metadata(event) if isinstance(runtime, GuardedRuntime) else event
                )

        try:
            if self.hotel_receipt and message.hotel_clicks and message.hotel_stays:
                # 选择和报价已在 submit 事务中落库。只有本轮核实的纯选择可直接回复。
                async with asyncio.timeout(limit):
                    reply = await self.hotel_receipt(context)
                if self.cancelled[context.run_id].is_set():
                    raise asyncio.CancelledError
                if reply:
                    emit(RuntimeEvent(context, "started"))
                    emit(RuntimeEvent(context, "text", text=reply))
                    outcome = RuntimeOutcome(reply)
                    return
                limit = max(0.0, limit - (time.monotonic() - started))
            policy = planning_limits(automated=self.limit_tool_calls)
            executor = TravelToolExecutor(
                TravelService(
                    self.database, today=self.travel_today, display_scoring=self.display_scoring
                ),
                max_calls=policy.max_calls,
                max_validations=policy.max_validations,
            )
            runtime = self._runtime(message.mode, executor)
            identity = runtime.identity
            agent = Agent(runtime)
            deadline = asyncio.timeout(limit)
            async with deadline:
                result = await agent.run(
                    context,
                    message.text,
                    emit,
                    cancelled=self.cancelled[context.run_id],
                )
            if deadline.expired():
                expired()
            outcome = (
                RuntimeOutcome(text=result.outcome.text, code="timeout", reason="run_timeout")
                if deadline.expired()
                else result.outcome
            )
            outcome = replace(outcome, text=scrub_internal_ids(outcome.text))
        except asyncio.CancelledError:
            outcome = RuntimeOutcome(code="cancelled", reason="cancelled")
        except TimeoutError:
            expired()
            outcome = RuntimeOutcome(code="timeout", reason="run_timeout")
        except Exception:
            outcome = RuntimeOutcome(code="provider_error", reason="execution_failed")
        finally:
            # GuardedRuntime 已等待进程树退出和费用结算，不让后续 Trace 导出占用执行槽。
            if self.foreground is not None:
                self.foreground.release(context)
            queue.put_nowait(None)
            trace(
                "run_finished",
                context.run_id,
                status="completed" if outcome.code is None else outcome.code,
                error_code=outcome.code,
                reason=outcome.reason,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            try:
                await consumer
                if transient and outcome.code:
                    # 失败说明来自封闭码；模型已生成的可见文字保留，流式中间事件仍裁剪。
                    detail = upstream_error_text(outcome.reason) or f"执行未完成：{outcome.code}"
                    if outcome.external is not None:
                        detail += "\n" + external_explanation(outcome.external)
                    outcome = replace(
                        outcome,
                        text="\n\n".join(text for text in (detail, outcome.text) if text),
                    )
                extract = (
                    self.memory_extractor is not None
                    and outcome.code is None
                    and message.mode != "offline"
                )
                if extract:  # 终态提交前先登记，读到completed的请求一定同时看到memory_pending
                    self.extraction_pending.add(context.run_id)
                async with transaction(self.database) as db:
                    await runs.finish(db, context, outcome)
                if extract:
                    self._start_extraction(context)
                if identity is not None:
                    metadata = (
                        runtime.trace_metadata if isinstance(runtime, GuardedRuntime) else None
                    )
                    await self._trace(context, identity, metadata)
            except Exception as error:
                self.persistence_failures[context.run_id] = context
                # 数据库错误正文可能含条件/连接信息，只保留异常类型与标准SQLSTATE定位。
                kind, sqlstate = database_error_details(error)
                LOGGER.error(
                    "TaskRun persistence failed: %s error=%s sqlstate=%s",
                    context.run_id,
                    kind,
                    sqlstate,
                )
            finally:
                if context.run_id not in self.extractions:  # 终态落库失败：不会再抽取
                    self.extraction_pending.discard(context.run_id)
                self.cancelled.pop(context.run_id, None)
                self.tasks.pop(context.run_id, None)

    async def _trace(
        self, context: RunContext, identity: RuntimeIdentity, metadata: TraceMetadata | None = None
    ) -> None:
        """仅从已提交事件导出脱敏Trace；失败不能覆盖业务终态。"""
        try:
            recorded: list[RuntimeEvent] = []
            hotel_observations: list[HotelObservation] = []
            async with transaction(self.database) as db:
                row = await runs.owned(db, context.user_id, context.run_id)
                if row is None or row.session_id != context.session_id:
                    return
                anchor = row.trace_id
                condition = await requests.owned_request(db, context)
                revision = condition.revision if condition else None
                after = 0
                adapter = TypeAdapter(RuntimeEvent)
                while rows := await runs.events(db, context.run_id, after):
                    for stored in rows:
                        event = adapter.validate_python(stored.payload)
                        recorded.append(event)
                        if stored.commerce_score is not None:
                            hotel_observations.append(
                                HotelObservation(
                                    stored.sequence, event.occurred_at, stored.commerce_score
                                )
                            )
                    after = rows[-1].sequence
            path = (
                self.trace_directory
                / str(context.user_id)
                / str(context.session_id)
                / f"{context.run_id}.jsonl"
            )
            await asyncio.to_thread(
                write_trace,
                path,
                recorded,
                identity,
                metadata=metadata,
                trace_cloud=self.trace_cloud,
                trace_id=anchor,
                revision=revision,
                hotel_observations=hotel_observations,
            )
        except Exception:
            LOGGER.warning("TaskRun Trace unavailable: %s", context.run_id)

    async def close(self) -> None:
        for event in self.cancelled.values():
            event.set()
        await asyncio.gather(*tuple(self.tasks.values()), return_exceptions=True)
        await asyncio.gather(*tuple(self.extractions.values()), return_exceptions=True)
