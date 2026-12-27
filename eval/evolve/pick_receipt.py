"""只读临时评测库。双重核对已落库的选店事实，绝不改写失败状态或重试模型。"""

from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import pairwise

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.adapters.evaluation_faults import is_eval_database
from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext, RuntimeEvent, error_code
from backend.domain.hotel_flow import current_picks
from backend.domain.hotels import HotelOffer
from backend.domain.travel_request import TravelRequest
from backend.persistence import bookings, plans, runs, sessions
from backend.persistence import travel as requests
from backend.persistence.models import ChoiceCardRow, TaskRunRow
from backend.services import conversation
from backend.services.common import ServiceError, transaction
from backend.services.hotels import cards, validate_hotel_selection
from backend.services.memory import MemoryService
from backend.services.runs import MessageInput
from backend.services.travel import TravelService, request_from_row
from backend.tools.dispatch import receipt_only, stay_selection_only
from eval.v3.user import DEFAULT_PICK_TEXT

_EVENT = TypeAdapter(RuntimeEvent)
_ACK = "已记录你的酒店选择，尚未预订或付款。"


def worker_failure(context: RunContext, events: Sequence[RuntimeEvent]) -> bool:
    """仅接受由调用者从 GuardedRuntime.observed_events 取得的同轮私有事件。"""
    if len(events) != 2:
        return False
    start, end = events
    return (
        start == RuntimeEvent(context, "started", occurred_at=start.occurred_at)
        and end
        == RuntimeEvent(context, "failed", code="provider_error", occurred_at=end.occurred_at)
        and start.occurred_at.utcoffset() is not None
        and end.occurred_at.utcoffset() is not None
        and start.occurred_at <= end.occurred_at
    )


async def _recent(
    db: AsyncSession, context: RunContext, worker: Sequence[RuntimeEvent] | None
) -> tuple[TaskRunRow, TaskRunRow] | None:
    pair = await runs.adjacent_pair(db, context)
    if not pair:
        return None
    run, panel = pair
    if run.answer or run.user_text != DEFAULT_PICK_TEXT:
        return None
    events = [_EVENT.validate_python(e.payload) for e in await runs.events(db, run.id, 0)]
    if worker is None:
        # started 可能还在写队列中。绝不接管已有输出、失败或工具事件的执行。
        if (
            run.status != "running"
            or run.error_code
            or run.finished_at
            or run.last_sequence not in (0, 1)
            or len(events) > 1
            or any(
                e != RuntimeEvent(context, "started", occurred_at=e.occurred_at)
                or e.occurred_at < run.created_at
                for e in events
            )
        ):
            return None
        return run, panel
    if (
        run.status != "failed"
        or run.error_code not in ("blocked", "provider_error")
        or run.last_sequence != 2
        or not run.finished_at
        or len(events) != 2
    ):
        return None
    first, last = events
    if (
        first != RuntimeEvent(context, "started", occurred_at=first.occurred_at)
        or last
        != RuntimeEvent(
            context,
            "failed",
            code=error_code(run.error_code),
            reason=last.reason,
            occurred_at=last.occurred_at,
        )
        or last.reason not in (None, "local_guard")
        or (run.error_code == "blocked" and last.reason != "local_guard")
        or not run.created_at
        <= first.occurred_at
        <= worker[0].occurred_at
        <= worker[1].occurred_at
        <= last.occurred_at
        <= run.finished_at
    ):
        return None
    return run, panel


async def _displayed(
    db: AsyncSession, panel: TaskRunRow, request: TravelRequest, record: EvidenceRecord
) -> bool:
    """核对紧邻的已完成话轮最后一次酒店展示，旧版点击也要匹配同张卡。"""
    if (
        record.request_revision != request.revision
        or record.status != "verified"
        or record.data_mode not in ("fixture", "synthetic")
    ):
        return False
    offer = HotelOffer.model_validate(record.value)
    if (
        not panel.finished_at
        or offer.data_mode != record.data_mode
        or record.field_path != "hotel_offer"
        or record.entity_id != str(offer.offer_id)
        or offer.quoted_at > panel.finished_at
        or offer.expires_at <= datetime.now(UTC)
    ):
        return False
    expected = cards((record,), request)[0]
    ctx = RunContext(panel.user_id, panel.session_id, panel.id)
    for raw in reversed(await runs.presentations(db, panel.id)):
        event = _EVENT.validate_python(raw)
        visible = event.presentation or {}
        data = visible.get("data")
        if not isinstance(data, dict) or data.get("component") != "hotel_comparison":
            continue
        shown = data.get("cards")
        if (
            event.context != ctx
            or event.tool_name != "present_travel_result"
            or visible.get("status") != "ok"
            or not isinstance(shown, list)
            or not panel.created_at <= event.occurred_at <= panel.finished_at
            or not offer.quoted_at <= event.occurred_at < offer.expires_at
            or not record.retrieved_at <= event.occurred_at < record.valid_until
        ):
            return False
        matches = [
            c
            for c in shown
            if isinstance(c, dict) and c.get("evidence_id") == str(record.evidence_id)
        ]
        return len(matches) == 1 and all(matches[0].get(k) == v for k, v in expected.items())
    return False


async def _stay_goal(db: AsyncSession, panel: TaskRunRow, cutoff: datetime | None) -> str | None:
    """未显式登记目标时，只接受完整的一次或两次连续询价与选店，不能跳过前文。"""
    previous = list(
        await db.scalars(
            select(TaskRunRow)
            .where(
                TaskRunRow.user_id == panel.user_id,
                TaskRunRow.session_id == panel.session_id,
                TaskRunRow.created_at <= panel.created_at,
            )
            .order_by(TaskRunRow.created_at.desc())
            .limit(4)
        )
    )
    if (
        len(previous) not in (1, 3)
        or previous[0].id != panel.id
        or (cutoff and previous[-1].created_at < cutoff)
        or any(t.status != "completed" or t.error_code or not t.user_text for t in previous)
        or any(
            not t.finished_at or t.finished_at > newer.created_at for newer, t in pairwise(previous)
        )
        or (len(previous) == 3 and previous[1].user_text != DEFAULT_PICK_TEXT)
        or any(
            t.prompt != t.user_text or not stay_selection_only(t.user_text or "")
            for t in previous[::2]
        )
    ):
        return None
    return panel.user_text


async def _confirmed(
    db: AsyncSession, ctx: RunContext, worker: Sequence[RuntimeEvent] | None
) -> bool:
    if not await sessions.get_session(db, ctx.user_id, ctx.session_id, lock=True):
        return False
    pair = await _recent(db, ctx, worker)
    row = await requests.read_request(db, ctx)
    if not pair or not row:
        return False
    run, panel = pair
    request = request_from_row(row)
    # current_pick_text 只为运行中的工具授权。失败后以同一事务核实本轮真实选择。
    stays = conversation.selected_hotel_stays(row, ctx, request.revision)
    if request.segments or len(stays) != 1:
        return False
    expected = MessageInput(
        client_message_id=run.client_message_id,
        text=DEFAULT_PICK_TEXT,
        expected_revision=request.revision,
        hotel_stays=stays,
    )
    if run.prompt != expected.selected_prompt():
        return False
    pending = await db.scalar(
        select(ChoiceCardRow.id)
        .where(
            ChoiceCardRow.session_id == ctx.session_id,
            ChoiceCardRow.answered_option_id.is_(None),
            ChoiceCardRow.content["superseded"].as_boolean().is_not(True),
        )
        .limit(1)
    )
    if (
        pending
        or await plans.for_session(db, ctx)
        or await bookings.for_session(db, ctx.user_id, ctx.session_id)
    ):
        return False
    user = await sessions.get_user(db, ctx.user_id)
    if not user:
        return False
    dialogue = await conversation.snapshot(db, row, request, ctx, after=MemoryService.cutoff(user))
    await validate_hotel_selection(db, ctx, request, stays)
    flow, records = await conversation.active_hotel_flow(db, row, ctx, request, datetime.now(UTC))
    stay = stays[0]
    pick = current_picks(flow, request).get(stay.check_in)
    if (
        not pick
        or pick.source != "button"
        or pick.evidence_id != stay.hotel_evidence_id
        or pick.check_out != stay.check_out
        or not pick.ranking_origin
    ):
        return False
    origin = pick.ranking_origin
    if not (
        origin.method == "button"
        and origin.run_id == run.id
        and origin.revision == request.revision
        and (
            origin.display_run_id == panel.id
            or (worker is not None and origin.display_run_id is None)
        )
        and await _displayed(db, panel, request, records[pick.evidence_id])
    ):
        return False
    if worker is None and dialogue.get("goal_prompt") is None:
        dialogue["goal_prompt"] = await _stay_goal(db, panel, MemoryService.cutoff(user))
    if not dialogue.get("goal_prompt") or not receipt_only(
        {"selected_hotel_stays": stays, "conversation": dialogue},
        run.user_text or "",
        verified_panel=worker is None,
    ):
        return False
    return True


async def recover(
    travel: TravelService, context: RunContext, events: Sequence[RuntimeEvent]
) -> str | None:
    """返回独立于模型答复的业务事实。缺一项证据就保留原状态，不发回执。"""
    if (
        not worker_failure(context, events)
        or not is_eval_database(travel.database.engine.url.render_as_string(hide_password=False))
        or travel.live is not None
    ):
        return None
    try:
        async with transaction(travel.database) as db:
            if await _confirmed(db, context, events):
                return _ACK
    except (KeyError, TypeError, ValueError, ServiceError):
        return None
    return None


async def acknowledge(travel: TravelService, context: RunContext) -> str | None:
    """仅供本机评测库。只在本轮开始、服务已核验纯点击时给出事实回执。"""
    if (travel.live is not None and travel.live.data_mode != "synthetic") or not is_eval_database(
        travel.database.engine.url.render_as_string(hide_password=False)
    ):
        return None
    try:
        current = await travel.read_request(context)
        if await travel.current_pick_text(context, current.revision) != DEFAULT_PICK_TEXT:
            return None
        async with transaction(travel.database) as db:
            if not await _confirmed(db, context, None):
                return None
    except (KeyError, TypeError, ValueError, ServiceError):
        return None
    return _ACK
