"""v3脚本化用户：逐步对RunService执行；只有显式facts兜底时才会调用LLM。"""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.choices import ChoiceSelection
from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.hotel_flow import HotelClicks, lodging_segments
from backend.domain.itinerary import HotelStay
from backend.domain.travel_request import TravelRequest
from backend.persistence import plans, runs
from backend.persistence.models import ChoiceCardRow
from backend.providers.claude_agent.budget import LINK_BATCH, QUARTET_BATCH
from backend.providers.claude_agent.paid_eval import active_paid_stage
from backend.services.common import ServiceError, transaction
from backend.services.plans import PlanService
from backend.services.runs import MessageInput, RunService
from backend.services.sessions import DemoLogin
from eval.core.database import DatabaseEvaluation
from eval.grading.claims import ClaimFacts
from eval.simulator.run import UserAction, page
from eval.v3.cases import (
    CardStep,
    DbCheck,
    DraftDiffCheck,
    FieldUnsetThroughCheck,
    HotelPickStep,
    NoCommissionLeakCheck,
    Step,
    V3Case,
)
from eval.v3.edit_observation import scoped_edits
from eval.v3.facts import (
    Snapshot,
    hotel_presentations,
    hotel_segments,
    latest_hotel_segment,
    predicate_matches,
    read_snapshot,
)
from eval.v3.score import CardObs, Observation, TurnObs

IDK_TEXT = "不知道，你决定吧。"
DEFAULT_PICK_TEXT = "我选这家酒店。"
DEFAULT_CARD_TEXT = "好的，按这个选。"
TAIL_TEXT = "都按你的建议来，不用再问我，把完整的行程草稿排好。"
TAIL_CARD = CardStep(kind="trip_ask", if_missing="skip")
ABANDON_GRACE_S = 60.0

type StructuredCall = Callable[..., tuple[str, dict[str, object]]]
type FactsReader = Callable[[RunContext, list[TurnObs]], Awaitable[ClaimFacts]]
type PromptReader = Callable[[RunContext], Awaitable[str | None]]


def without_clicked_cards(obs: Observation) -> Observation:
    """在完全相同的观测上保留旧评分结果，不重放模型，也不更改原始观测。"""
    return replace(
        obs,
        claim_facts=replace(obs.claim_facts, clicked_kind=None),
        turns=tuple(
            replace(t, claim_facts=replace(t.claim_facts, clicked_kind=None))
            if t.claim_facts and t.claim_facts.clicked_kind
            else t
            for t in obs.turns
        ),
    )


async def answered_card(db: AsyncSession, context: RunContext) -> bool:
    """对齐 extraction_runs，普通文字确认也会写入 answered_run_id。"""
    return (
        await db.scalar(
            select(ChoiceCardRow.id)
            .where(
                ChoiceCardRow.session_id == context.session_id,
                ChoiceCardRow.answered_run_id == context.run_id,
            )
            .limit(1)
        )
        is not None
    )


@dataclass
class ScriptResult:
    card_clicks: int = 0
    form_submissions: int = 0
    turns: list[TurnObs] = field(default_factory=list)
    step_unavailable: int | None = None
    step_unavailable_detail: str | None = None
    infra_error: str | None = None
    memory_unavailable: int = 0
    memory_responses: int = 0
    memory_expected: int = 0
    users: dict[str, UUID] = field(default_factory=dict)
    current_user: str = "A"
    context: RunContext | None = None
    sessions: list[RunContext] = field(default_factory=list)
    before_steps: dict[int, Snapshot] = field(default_factory=dict)
    after_edits: dict[int, Snapshot] = field(default_factory=dict)
    step_requests: list[tuple[int, TravelRequest]] = field(default_factory=list)
    step_saved_plans: list[tuple[int, bool]] = field(default_factory=list)
    card_payloads: list[dict[str, object]] = field(default_factory=list)
    conditional_reply_predicates: list[tuple[str, ...]] = field(default_factory=list)


class StepUnavailable(Exception):
    """脚本步骤无法执行，异常参数只放固定诊断码。"""

    @classmethod
    def rejected(cls, action: str, error: ServiceError) -> "StepUnavailable":
        detail = f"{action}:service:{error.status}:{error.code}"
        # ServiceError 的正文可能包含条件或ID，只允许已知的固定原因进入评测结果。
        if error.reason in {"revision_stale", "evidence_missing", "evidence_stale:hotel_offer"}:
            detail += f":{error.reason}"
        return cls(detail)


def card_kind(row: ChoiceCardRow) -> str:
    if row.kind == "form" and row.content.get("purpose") == "trip_ask":
        return "trip_ask"
    return row.kind


def group_keys(row: ChoiceCardRow) -> tuple[str, ...]:
    form = row.content.get("form")
    groups = form.get("groups") if isinstance(form, dict) else None
    if not isinstance(groups, list):
        return ()
    return tuple(str(g["key"]) for g in groups if isinstance(g, dict) and "key" in g)


def choose_card(cards: list[dict[str, object]], rank: str | int) -> dict[str, object] | None:
    if not cards:
        return None
    if rank == "first":
        return cards[0]
    if rank == "last":
        return cards[-1]
    if isinstance(rank, int):
        return cards[rank] if rank < len(cards) else None
    priced: list[tuple[Decimal, dict[str, object]]] = []
    for card in cards:
        try:
            priced.append((Decimal(str(card["total"])), card))
        except (KeyError, InvalidOperation):
            continue
    return min(priced, key=lambda pair: pair[0])[1] if priced else None


def asks_question(answer: str) -> bool:
    return bool(re.search(r"[？?]", answer[-200:]))


def effective_answers(
    card: dict[str, object], scripted: object
) -> dict[str, tuple[str, ...]] | None:
    """表单卡提交必须带 answers（服务端 422 拒绝 None）。

    出题规范约定脚本可以不写 answers、按卡片默认选项确认，所以先把卡上
    每组的预选值（selected）组装成默认答案，脚本显式写的 answers 再覆盖同名组。
    非表单卡保持 None（服务端禁止普通选择混填表单答案）。
    """
    form = card.get("form")
    if not isinstance(form, dict):
        return None  # 非表单卡的脚本按加载器约束不会带 answers，保持 None
    groups = form.get("groups")
    answers: dict[str, tuple[str, ...]] = {}
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict):
                continue
            selected = group.get("selected")
            if isinstance(selected, list) and selected:
                answers[str(group["key"])] = tuple(str(v) for v in selected)
    if isinstance(scripted, dict):
        # 脚本写死的答案只能落在卡上实际有的组里：某个组已被服务端跳过
        # （例如儿童情况已从对话得知）时硬塞会让服务端以“答案包含卡片没有的题目”拒绝整卡。
        present = set(answers) | {
            str(g["key"]) for g in groups or [] if isinstance(g, dict) and "key" in g
        }
        for group in groups or []:
            if not isinstance(group, dict) or not group.get("allow_text") or "key" not in group:
                continue
            name = str(group["key"])
            typed = f"{name}_text"
            present.add(typed)
            if typed in scripted:
                answers.pop(name, None)  # 自填与预选互斥，明确双填仍交给服务端校验
        for key, values in scripted.items():
            if str(key) in present:
                answers[str(key)] = tuple(str(v) for v in values)
    return answers


class ScriptRunner:
    def __init__(
        self,
        case: V3Case,
        business: DatabaseEvaluation,
        service: RunService,
        events: dict[UUID, list[RuntimeEvent]],
        *,
        mode: str,
        root: Path,
        prompt_reader: PromptReader,
        structured: StructuredCall | None = None,
        facts_reader: FactsReader | None = None,
    ) -> None:
        self.case, self.business, self.service, self.events = case, business, service, events
        self.mode, self.root, self.prompt_reader = mode, root, prompt_reader
        self.facts_reader = facts_reader
        self.structured = structured  # None=不得调用LLM（离线）
        self.result = ScriptResult()
        self.fresh = False
        self.picks: dict[int, HotelStay] = {}
        self.before_steps = {
            check.after_step for check in case.checks if isinstance(check, DraftDiffCheck)
        }
        self.edit_steps = {check.after_step for check in scoped_edits(case)}
        self.last_edit = 0
        self.through_step = max(
            (
                check.through_step
                for check in case.checks
                if isinstance(check, FieldUnsetThroughCheck) and check.field != "saved_plan"
            ),
            default=0,
        )
        self.saved_plan_through_step = max(
            (
                check.through_step
                for check in case.checks
                if isinstance(check, FieldUnsetThroughCheck) and check.field == "saved_plan"
            ),
            default=0,
        )
        self.step_number = 0
        self.skipped: dict[int, Step] = {}
        self.replaying = False
        self.capture_cards = any(isinstance(check, NoCommissionLeakCheck) for check in case.checks)
        self.min_per_day = max(
            (
                check.min_per_day or 2
                for check in case.checks
                if isinstance(check, DbCheck) and check.assert_ == "draft_min_places"
            ),
            default=2,
        )

    @property
    def context(self) -> RunContext:
        assert self.result.context is not None
        return self.result.context

    async def start(self, user_id: UUID, session_id: UUID) -> None:
        self.result.users["A"] = user_id
        self.result.context = RunContext(user_id, session_id)
        self.result.sessions.append(self.result.context)

    async def new_session(self) -> None:
        session = await self.business.sessions.new_session(self.context.user_id)
        self.result.context = RunContext(self.context.user_id, session.session_id)
        self.result.sessions.append(self.result.context)
        self.fresh = True
        self.picks.clear()
        self.skipped.clear()
        self.last_edit = 0

    async def switch_user(self, label: str) -> None:
        if label not in self.result.users:
            identity = await self.business.sessions.create_demo_user(
                DemoLogin(display_name=f"v3用户{label}")
            )
            self.result.users[label] = identity.user_id
        self.result.current_user = label
        session = await self.business.sessions.new_session(self.result.users[label])
        self.result.context = RunContext(self.result.users[label], session.session_id)
        self.result.sessions.append(self.result.context)
        self.fresh = True
        self.picks.clear()
        self.skipped.clear()
        self.last_edit = 0

    async def run(self) -> ScriptResult:
        try:
            for number, step in enumerate(self.case.user_script, start=1):
                if not await self.step(number, step.action, step):
                    break
            else:
                if (
                    self.case.user_script[-1].confirm_plan
                    and len(self.case.user_script) not in self.skipped
                ):
                    return self.result  # 末步已确认，不回放之前跳过的选店或补齐提示。
                if (
                    await self.finish_script()
                    and not self.case.requires_draft
                    and not self.last_edit
                ):
                    await self.extra_turns()
        except StepUnavailable as error:
            self.result.step_unavailable = self.step_number
            self.result.step_unavailable_detail = str(error)
        except ServiceError as error:
            self.result.infra_error = f"service:{error.status}"
        return self.result

    async def step(self, number: int, action: str, step: object) -> bool:
        """返回False=脚本应停止（放弃/基础设施错误）。"""
        assert isinstance(step, Step)
        self.step_number = number
        if step.when or number in self.before_steps:
            snapshot = await read_snapshot(self.business, self.context)
            if step.when:
                events = self.session_events()
                if not all(
                    predicate_matches(predicate, snapshot, events, min_per_day=self.min_per_day)
                    for predicate in step.when
                ):
                    self.skipped[number] = step
                    return True
            if number in self.before_steps:
                self.result.before_steps[number] = snapshot
        completed = await self.perform(number, action, step)
        if completed and number in self.edit_steps and number not in self.skipped:
            # 必须在后续脚本或补答之前取证，后来的修复不能倒算成本轮成功。
            self.result.after_edits[number] = await read_snapshot(self.business, self.context)
            self.last_edit = number
        return completed

    async def perform(self, number: int, action: str, step: Step) -> bool:
        match action:
            case "say":
                assert step.say is not None
                return await self.submit(
                    step.say, conditional_predicates=() if self.replaying else step.when or ()
                )
            case "card":
                assert step.card is not None
                return await self.click_card(step.card, step.say, number)
            case "skip_hotels":
                request = await self.business.travel.read_request(self.context)
                if not lodging_segments(request):
                    raise StepUnavailable("skip_hotels:no_stay")
                return await self.submit(
                    step.say or "我自己解决住宿，先跳过选店。",
                    skip_hotels=True,
                    expected_revision=request.revision,
                    rejected_is_step=True,
                    note="跳过住宿",
                )
            case "hotel_pick":
                assert step.hotel_pick is not None
                return await self.pick_hotel(
                    step.hotel_pick,
                    segment_history=f"hotel_list_shown:{step.hotel_pick.segment}"
                    in (step.when or ()),
                )
            case "new_session":
                await self.new_session()
            case "switch_user":
                assert step.switch_user is not None
                await self.switch_user(step.switch_user)
            case "confirm_plan":
                await self.confirm_plan()
        return True

    def session_events(self) -> list[RuntimeEvent]:
        return sorted(
            [
                event
                for run_events in self.events.values()
                for event in run_events
                if event.context.session_id == self.context.session_id
            ],
            key=lambda event: event.occurred_at,
        )

    async def confirm_plan(self) -> None:
        async with transaction(self.business.sessions.database) as db:
            row = await plans.latest_draft(db, self.context)
            draft_id = row.id if row else None
        if draft_id is None:
            raise StepUnavailable("confirm_plan:missing_draft")
        try:
            await PlanService(self.business.travel).confirm(self.context.user_id, draft_id)
        except ServiceError as error:
            raise StepUnavailable.rejected("confirm_plan", error) from error

    async def click_card(
        self,
        step: CardStep,
        text: str | None,
        number: int,
        *,
        current: dict[str, object] | None = None,
        conditional_predicates: tuple[str, ...] = (),
    ) -> bool:
        if current is None:
            current = await page(self.business, self.context)
        choices = current["choices"]
        assert isinstance(choices, list)
        match = next((c for c in choices if self.matches_kind(c, step.kind)), None)
        if match is None:
            if step.if_missing == "skip":
                if number:
                    self.skipped[number] = self.case.user_script[number - 1]
                    self.result.before_steps.pop(number, None)
                return True
            raise StepUnavailable("card:missing")
        options = {o["option_id"] for o in match["options"]}
        option = step.option or match.get("default_option_id") or "confirm"
        if option not in options:
            raise StepUnavailable("card:missing_option")
        request = await self.business.travel.read_request(self.context)
        selection = ChoiceSelection(
            choice_id=UUID(str(match["choice_id"])),
            option_id=str(option),
            answers=effective_answers(match, step.answers),
        )
        return await self.submit(
            text or DEFAULT_CARD_TEXT,
            selection=selection,
            expected_revision=request.revision,
            rejected_is_step=True,
            note=f"点击{step.kind}卡：{option}",
            conditional_predicates=conditional_predicates,
        )

    @staticmethod
    def matches_kind(card: dict[str, object], kind: str) -> bool:
        form = card.get("form")
        purpose = form.get("purpose") if isinstance(form, dict) else None
        if kind == "trip_ask":
            return card.get("kind") == "form" and purpose == "trip_ask"
        if kind == "form":
            return card.get("kind") == "form" and purpose != "trip_ask"
        return card.get("kind") == kind

    async def pick_hotel(self, step: HotelPickStep, *, segment_history: bool = False) -> bool:
        request = await self.business.travel.read_request(self.context)
        events = self.session_events()
        fallback_range = (
            request.start_date.isoformat() if request.start_date else None,
            request.end_date.isoformat() if request.end_date else None,
        )
        panel = None
        if segment_history:
            segment = latest_hotel_segment(events, step.segment, fallback_range)
            segment_count = len(lodging_segments(request))
        else:
            panel, data = next(
                (
                    (event, data)
                    for event in reversed(events)
                    for data in hotel_presentations((event,))
                ),
                (None, None),
            )
            segments = hotel_segments(data, fallback_range) if data is not None else []
            segment_count = len(segments)
            segment = segments[step.segment] if step.segment < segment_count else None
        if segment is None:
            raise StepUnavailable("hotel_pick:missing_segment")
        cards = segment["cards"]
        assert isinstance(cards, list)
        card = choose_card(cards, step.rank)
        if card is None or not segment["check_in"] or not segment["check_out"]:
            raise StepUnavailable("hotel_pick:missing_card_or_dates")
        try:
            self.picks[step.segment] = HotelStay(
                check_in=date.fromisoformat(str(segment["check_in"])),
                check_out=date.fromisoformat(str(segment["check_out"])),
                hotel_evidence_id=UUID(str(card["evidence_id"])),
            )
        except (ValueError, KeyError) as error:
            raise StepUnavailable("hotel_pick:invalid_stay") from error
        if len(self.picks) < segment_count:
            return True  # 段未选齐：继续累积，不产生run
        stays = tuple(self.picks[i] for i in sorted(self.picks))
        self.picks.clear()
        # 仅传已实际用于选卡的那次展示。不同批次拼成的多段选择没有单一来源。
        clicks = None
        if (
            panel
            and segment_count == 1
            and panel.context.user_id == self.context.user_id
            and panel.kind == "presentation"
            and panel.presentation
            and panel.presentation.get("status") == "ok"
        ):
            clicks = HotelClicks(
                display_run_id=panel.context.run_id, evidence_ids=(stays[0].hotel_evidence_id,)
            )
        return await self.submit(
            DEFAULT_PICK_TEXT,
            hotel_stays=stays,
            hotel_clicks=clicks,
            expected_revision=request.revision,
            rejected_is_step=True,
            note="选定各段酒店",
        )

    async def finish_script(self) -> bool:
        # 同一会话的晚到事实可以解锁先前跳过的步骤。每次成功只消费一次。
        tails = 0
        for cycle in range(1, 4):
            acted = False
            self.replaying = True
            # 局改后不再代用户追认旧提示、点默认表单或授权整稿重排。保留后续显式步骤。
            for number in sorted(n for n in self.skipped if n > self.last_edit):
                step = self.skipped.pop(number)
                if not await self.step(number, step.action, step):
                    return False
                if number not in self.skipped:
                    labels = step.when or (f"card:{step.card.kind}" if step.card else step.action,)
                    self.result.conditional_reply_predicates.append(
                        tuple(f"replay:{label}" for label in labels)
                    )
                    acted = True
            self.replaying = False
            self.step_number = 0
            if self.case.requires_draft and tails < 2 and not self.last_edit:
                try:
                    tail = await self.tail_action()
                except StepUnavailable:
                    self.step_number = len(self.case.user_script) + cycle
                    raise
                if tail is False:
                    return False
                if tail is True:
                    tails += 1
                    acted = True
            if not acted:
                break
        return True

    async def tail_action(self) -> bool | None:
        current = await page(self.business, self.context)
        choices = current["choices"]
        assert isinstance(choices, list)
        if any(self.matches_kind(choice, "trip_ask") for choice in choices):
            return await self.click_card(
                TAIL_CARD, None, 0, current=current, conditional_predicates=("tail:card",)
            )
        snapshot = await read_snapshot(self.business, self.context)
        for name in ("no_draft", "no_clean_draft", "draft_sparse"):
            if predicate_matches(name, snapshot, (), min_per_day=self.min_per_day):
                return await self.submit(TAIL_TEXT, conditional_predicates=(f"tail:{name}",))
        return None

    async def extra_turns(self) -> None:
        policy = self.case.fallback
        for _ in range(policy.max_extra_turns):
            if not self.result.turns or not asks_question(self.result.turns[-1].answer):
                return
            text = await self.fallback_text()
            if text is None or not await self.submit(text):
                return

    async def fallback_text(self) -> str | None:
        policy = self.case.fallback.policy
        if policy == "idk":
            return IDK_TEXT
        if policy != "facts" or self.structured is None:
            return None
        payload = {
            "persona": "简短耐心的旅行用户",
            "hidden_goal": "只按hidden_fields如实回答助手的问题；没有的信息就说不知道，不要编造",
            "hidden_fields": self.case.user_facts,
            "dialogue": [
                {"user_turn": t.index, "answer": t.answer} for t in self.result.turns[-4:]
            ],
            "page": {},
            "round": len(self.result.turns) + 1,
            "limit": len(self.case.user_script) + self.case.fallback.max_extra_turns,
        }
        response, _ = await asyncio.to_thread(self.structured, "simulator", payload, self.root)
        try:
            action = UserAction.model_validate_json(response)
        except ValidationError:
            return None
        return action.text if action.kind == "message" else None

    async def submit(
        self,
        text: str,
        *,
        selection: ChoiceSelection | None = None,
        hotel_stays: tuple[HotelStay, ...] | None = None,
        hotel_clicks: HotelClicks | None = None,
        expected_revision: int | None = None,
        rejected_is_step: bool = False,
        skip_hotels: bool | None = None,
        note: str = "",
        conditional_predicates: tuple[str, ...] = (),
    ) -> bool:
        context = self.context
        message = MessageInput(
            client_message_id=uuid4(),
            text=text,
            mode="offline" if self.mode == "offline" else "deepseek",
            expected_revision=expected_revision,
            selection=selection,
            hotel_stays=hotel_stays,
            hotel_clicks=hotel_clicks,
            skip_hotels=skip_hotels,
        )
        try:
            view = await self.service.submit(context.user_id, context.session_id, message)
        except ServiceError as error:
            if rejected_is_step:
                action = (
                    "skip_hotels"
                    if skip_hotels
                    else "hotel_pick"
                    if hotel_stays is not None
                    else "card"
                )
                raise StepUnavailable.rejected(action, error) from error
            raise
        if selection is not None:
            self.result.card_clicks += 1
            if selection.answers is not None:
                self.result.form_submissions += 1
        if conditional_predicates:
            self.result.conditional_reply_predicates.append(conditional_predicates)
        run_context = RunContext(context.user_id, context.session_id, view.run_id)
        abandoned = await self.wait(run_context)
        # 记忆在轮次结束后异步抽取：等它落库(确认卡挂在本轮)再读本轮卡片和下一步页面。
        extraction = await self.service.memory_settled(view.run_id)
        if extraction is not None and extraction.events:
            self.events.setdefault(view.run_id, []).extend(extraction.events)
        final = await self.service.get(context.user_id, view.run_id)
        clicked_kind = None
        async with transaction(self.business.sessions.database) as db:
            if self.mode != "offline":
                if final.status == "completed" and not await answered_card(db, run_context):
                    self.result.memory_expected += 1
                    if extraction is not None and extraction.skipped is None:
                        self.result.memory_responses += 1
                    else:
                        self.result.memory_unavailable += 1
                elif extraction is not None and extraction.skipped != "no_source":
                    self.result.memory_unavailable += 1
            row = await runs.owned(db, context.user_id, view.run_id)
            finished = row.finished_at if row else None
            if (
                os.environ.get("TRAVEL_HISTORY_BATCH") in (QUARTET_BATCH, LINK_BATCH)
                and final.status == "completed"
                and row
                and row.session_id == context.session_id
                and selection is not None
                and not selection.also
            ):
                # 只认实际单卡提交和同会话已结束的来源轮，不能把脚本说明当成点选证据。
                selected = await db.get(ChoiceCardRow, selection.choice_id)
                if (
                    selected
                    and selected.session_id == context.session_id
                    and selected.answered_run_id == view.run_id
                    and selected.answered_option_id == selection.option_id
                    and any(
                        t.user == self.result.current_user
                        and t.session_id == str(context.session_id)
                        and t.run_id == str(selected.source_run_id)
                        and t.status == "completed"
                        for t in self.result.turns
                    )
                ):
                    clicked_kind = card_kind(selected)
            if 0 < self.step_number <= self.saved_plan_through_step:
                plan = await plans.for_session(db, run_context)
                self.result.step_saved_plans.append(
                    (self.step_number, bool(plan and plan.current_version))
                )
            card_rows = list(
                await db.scalars(
                    select(ChoiceCardRow).where(ChoiceCardRow.source_run_id == view.run_id)
                )
            )
        if self.capture_cards:
            self.result.card_payloads.extend(row.content for row in card_rows)
        prompt = await self.prompt_reader(run_context) if self.fresh else None
        turn = TurnObs(
            index=len(self.result.turns) + 1,
            user_text=text + (f"（{note}）" if note else ""),
            user=self.result.current_user,
            session_id=str(context.session_id),
            run_id=str(view.run_id),
            status=final.status,
            error_code=final.error_code,
            answer=final.answer,
            created_at=view.created_at,
            finished_at=finished,
            events=tuple(self.events.get(view.run_id, ())),
            cards=tuple(CardObs(card_kind(r), group_keys(r)) for r in card_rows),
            fresh_session=self.fresh,
            prompt_text=prompt,
            abandoned=abandoned,
        )
        self.fresh = False
        if self.facts_reader is not None:
            facts = await self.facts_reader(run_context, [*self.result.turns, turn])
            turn = replace(
                turn,
                claim_facts=replace(facts, clicked_kind=clicked_kind) if clicked_kind else facts,
            )
        self.result.turns.append(turn)
        if 0 < self.step_number <= self.through_step:
            self.result.step_requests.append(
                (self.step_number, await self.business.travel.read_request(run_context))
            )
        self.result.context = run_context
        if abandoned:
            return False
        if final.error_code in {"provider_error", "timeout", "rate_limited"} or (
            final.error_code == "unavailable" and active_paid_stage.get() is not None
        ):
            self.result.infra_error = final.error_code
            return False
        return True

    async def wait(self, context: RunContext) -> bool:
        """等run结束；只有题目设了patience_s才会超时取消并记为放弃，默认无限等待
        （profile自带的run超时仍生效，超时的run记为infra_error:timeout）。"""
        task = self.service.tasks.get(context.run_id)
        if task is None:
            return False
        done, _ = await asyncio.wait({task}, timeout=self.case.patience_s)  # None=不限时
        if done:
            return False
        try:
            await self.service.cancel(context.user_id, context.run_id)
        except ServiceError:
            # 取消时run恰好已结束：按“已完成”处理，不是放弃，也不是基础设施错误。
            await asyncio.wait({task}, timeout=ABANDON_GRACE_S)
            return False
        await asyncio.wait({task}, timeout=ABANDON_GRACE_S)
        return True
