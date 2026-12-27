"""P-361 临时库机制验证。与评测专用工具配置共享一份修复策略。"""

from dataclasses import dataclass

from backend.adapters.evaluation_faults import is_eval_database
from backend.domain.execution import RunContext
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.persistence import runs
from backend.services.common import transaction
from backend.tools.contracts import ToolResult
from backend.tools.intent_repair import Previous, Proposed, adjacent, propose
from backend.tools.travel import TravelToolExecutor

__all__ = ["Previous", "Proposed", "adjacent", "propose", "Outcome", "execute_update"]


@dataclass(frozen=True)
class Outcome:
    result: ToolResult
    actual: TravelRequest
    proposed: bool
    applied: bool
    verified: bool


async def execute_update(
    executor: TravelToolExecutor,
    context: RunContext,
    actor: ConversationRequestPatch,
    *,
    enabled: bool = False,
) -> Outcome:
    """隔离库内复用当前执行器的一次写入。校验失败只记录，绝不追加写入或自报成功。"""
    travel = executor.travel
    if travel.live is not None or not is_eval_database(
        travel.database.engine.url.render_as_string(hide_password=False)
    ):
        raise ValueError("只能在离线临时评测库运行")
    async with transaction(travel.database) as db:
        run = await runs.owned(db, context.user_id, context.run_id)
        if (
            not run
            or run.session_id != context.session_id
            or run.status != "running"
            or not run.user_text
        ):
            raise ValueError("没有本轮的可信输入")
        text = run.user_text
    current = await travel.read_request(context)
    candidate = propose(
        context,
        current,
        actor,
        text,
        today=travel.travel_today(),
        prior=await adjacent(travel, context),
    )
    selected = candidate.patch if enabled is True and candidate else actor
    result = await executor.execute(
        context,
        "update_travel_request",
        selected.model_dump(mode="json", by_alias=True, exclude_unset=True),
    )
    actual = await travel.read_request(context)
    verified = (
        result.code is None
        and candidate is not None
        and candidate.confirmed(context, actual, result.data)
    )
    return Outcome(result, actual, candidate is not None, selected is not actor, verified)
