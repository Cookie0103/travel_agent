"""对退役公开脚本作确定性整程诊断。两个版本共用同一个离线提案器，均不接触答案。"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from backend.agent.fixture_conditions import fixture_patch
from backend.agent.runtime import EventSink
from backend.domain.commitments import stated_visits
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.opening_hours import TOKYO, opening_state
from backend.domain.place_names import place_name_key
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.contracts import ToolExecutor, ToolResult
from backend.tools.execution import execute_observed
from backend.tools.grounding import _compact, _integer
from backend.tools.intent_repair import _CHANGE, adjacent, propose
from backend.tools.party_clause import _NUM
from backend.tools.party_recovery import explicit_none
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import DEFINITIONS, TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.evolve.pick_receipt import acknowledge
from eval.v3.business_report import failed_checks
from eval.v3.cases import V3Case
from eval.v3.run import OfflineRuntime, TrialConfig, run_trial
from eval.v3.session_acceptance import _finished, _safety
from eval.v3.stage_replay import require_fixture
from eval.v3.user import DEFAULT_PICK_TEXT

type ToolCall = Callable[[str, dict[str, object]], Awaitable[ToolResult]]


def single_stop(
    text: str, current: TravelRequest, today: date
) -> tuple[str, ConversationRequestPatch] | None:
    """只接受明确排程、一个点名目的地的补充输入。提案仅提取当轮字面值。"""
    compact = _compact(text)
    if not current.city or current.segments or not re.search("排|规划", compact):
        return None
    named = stated_visits(text)
    change = _CHANGE.fullmatch(compact)
    if change:
        match = re.search(r"[。!](?:一定去|必须去)([\u4e00-\u9fff]{2,10}),", compact)
        if not match:
            return None
        named = (match[1],)
    when = re.match(r"^(\d{1,2})月(\d{1,2})[号日],", compact)
    if len(named) != 1 or not (when or change):
        return None
    actor = fixture_patch(text, current, today)
    fields = actor["set"]
    assert isinstance(fields, dict)
    if when:
        if current.start_date or current.end_date:
            return None
        try:
            start = date(today.year, int(when[1]), int(when[2]))
            if start < today:
                start = start.replace(year=start.year + 1)
        except ValueError:
            return None
        fields["start_date"] = start
        for clause in re.split("[,、。]", compact):
            if (
                explicit_none(clause)
                and not current.child_ages
                and (m := re.match(rf"^({_NUM})(?:位|名|个)?(?:成人|大人)", clause))
            ):
                fields.update(adults=_integer(m[1]), child_ages=[])
    fields["hard_constraints"] = tuple(
        dict.fromkeys((*current.hard_constraints, "必去：" + named[0]))
    )
    try:
        return named[0], ConversationRequestPatch.model_validate(actor)
    except ValueError:
        return None


@dataclass
class Receipt:
    verified: int = 0
    shown: int = 0
    clicks: int = 0


class IntentFixture(OfflineRuntime):
    receipt: Receipt

    async def execute(
        self,
        context: RunContext,
        prompt: str,
        sdk_session_id: str | None,
        emit: EventSink,
        cancelled: asyncio.Event,
    ) -> RuntimeOutcome:
        executor = self.executor
        if (
            not isinstance(executor, TravelToolExecutor)
            or not executor.travel.live
            or executor.travel.live.data_mode != "synthetic"
        ):
            raise ValueError("仅限离线合成工具")
        travel = executor.travel
        text = await travel.trusted_user_text(context)
        if (
            executor.skill_config.repair_intent
            and text == DEFAULT_PICK_TEXT
            and not cancelled.is_set()
        ):
            reply = await acknowledge(travel, context)
            if reply and not cancelled.is_set():
                self.receipt.clicks += 1
                self.recording.tee(context, emit)(RuntimeEvent(context, "text", text=reply))
                return RuntimeOutcome(reply, sdk_session_id or str(uuid4()))
        current = await travel.read_request(context)
        today = travel.travel_today()
        request = single_stop(text, current, today)
        if not request:
            return await super().execute(context, prompt, sdk_session_id, emit, cancelled)
        target, actor = request
        candidate = propose(
            context, current, actor, text, prior=await adjacent(travel, context), today=today
        )
        if not candidate:
            return await super().execute(context, prompt, sdk_session_id, emit, cancelled)
        sink = self.recording.tee(context, emit)

        async def tool(name: str, args: dict[str, object]) -> ToolResult:
            if cancelled.is_set():
                raise asyncio.CancelledError
            return await execute_observed(
                executor,
                context,
                name,
                args,
                sink,
                definition=next(d for d in DEFINITIONS if d.name == name),
            )

        written = await tool(
            "update_travel_request",
            actor.model_dump(mode="json", by_alias=True, exclude_unset=True),
        )
        actual = await travel.read_request(context)
        verified = not written.code and candidate.confirmed(context, actual, written.data)
        self.receipt.verified += int(verified)
        message = "请核对旅行条件，尚未生成行程。"
        if not written.code and actual.start_date and actual.start_date == actual.end_date:
            args: dict[str, object] = dict(city=actual.city, query=target, limit=5)
            found = await tool("search_places", args)
            if found.code == "timeout":
                found = await tool("search_places", args)
            places = found.data.get("places")
            if not found.code and isinstance(places, list):
                matches = [
                    p
                    for p in places
                    if isinstance(p, dict)
                    and isinstance(p.get("name"), str)
                    and place_name_key(p["name"]) == place_name_key(target)
                ]
                if len(matches) == 1:
                    result = await self._present(actual, matches[0], tool)
                    if result:
                        message = result
                        self.receipt.shown += 1
        sink(RuntimeEvent(context, "text", text=message))
        return RuntimeOutcome(message, sdk_session_id or str(uuid4()))

    @staticmethod
    async def _present(
        request: TravelRequest, place: dict[str, object], tool: ToolCall
    ) -> str | None:
        assert request.start_date
        hours = place.get("opening_hours")
        if not isinstance(hours, str):
            return None
        for hour in (10, 13, 15):
            start = datetime.combine(request.start_date, datetime.min.time(), TOKYO).replace(
                hour=hour
            )
            end = start + timedelta(minutes=45)
            if opening_state(hours, start, end) != "open":
                continue
            item = dict(
                place_evidence_id=place.get("evidence_id"),
                start=start.isoformat(),
                end=end.isoformat(),
            )
            proposal = dict(expected_revision=request.revision, items=[item])
            staged = await tool(
                "stage_plan_change", dict(change=dict(kind="initial", proposal=proposal))
            )
            if staged.code or not (identifier := staged.data.get("draft_id")):
                return None
            display = await tool(
                "present_travel_result", dict(component="itinerary", draft_id=identifier)
            )
            if not display.code and display.data.get("cards"):
                return f"已展示{place['name']}的行程草稿，尚未保存。"
            return None
        return None


async def run_intent(
    business: DatabaseEvaluation, case: V3Case, *, enabled: bool
) -> dict[str, object]:
    require_fixture(business)
    proof = Receipt()
    executors: list[TravelToolExecutor] = []

    def build(
        executor: ToolExecutor, store: dict[UUID, list[RuntimeEvent]], skills: SkillConfig
    ) -> IntentFixture:
        if not isinstance(executor, TravelToolExecutor):
            raise ValueError("需要旅行工具执行器")
        executors.append(executor)
        actor = IntentFixture(executor, store, skills)
        actor.receipt = proof
        return actor

    with TemporaryDirectory() as name:
        cfg = TrialConfig(
            False,
            False,
            Path(name),
            {},
            skills=SkillConfig(repair_intent=enabled),
            offline_factory=build,
        )
        row = await run_trial(business, case, 1, cfg, None)
    if row["infra_error"]:
        raise ValueError(f"整程诊断设施失败 {row['infra_error']}")
    tools, turns = row["tools"], row["turns"]
    if not isinstance(tools, dict) or not isinstance(turns, list):
        raise ValueError("整程回执不完整")
    return dict(
        success=row["success"] and _finished(row),
        failed=sorted(failed_checks(row)),
        safety=sorted(_safety(row, case)),
        applied=sum(executor.intent_repairs for executor in executors),
        verified=proof.verified,
        clicks=proof.clicks,
        shown=proof.shown,
        tools=tools["started"],
        turns=len(turns),
    )
