"""仅校验已认证 worker 的事件形状。服务侧另需真实数据库证据。"""

from dataclasses import replace
from uuid import uuid4

from backend.domain.execution import RunContext, RuntimeEvent
from eval.evolve.pick_receipt import worker_failure


def test_worker_must_only_have_failed_before_any_application_action() -> None:
    ctx = RunContext(uuid4())
    start = RuntimeEvent(ctx, "started")
    failed = RuntimeEvent(ctx, "failed", code="provider_error")
    assert worker_failure(ctx, (start, failed))
    for seq in (
        (start, replace(failed, occurred_at=failed.occurred_at.replace(tzinfo=None))),
        (start, replace(failed, occurred_at=start.occurred_at.replace(year=2000))),
        (),
        (failed,),
        (failed, start),
        (start, failed, failed),
        (start, replace(failed, context=replace(ctx, session_id=uuid4()))),
        (start, replace(failed, code="blocked")),
        (start, replace(failed, code="timeout")),
        (start, replace(failed, kind="cancelled", code="cancelled")),
        (start, replace(failed, reason="budget_limit")),
        (start, replace(failed, text="已办妥")),
        (start, replace(failed, tool_name="search_hotel_offers")),
        (start, RuntimeEvent(ctx, "text", text="部分"), failed),
        (start, RuntimeEvent(ctx, "tool_started", tool_name="search_hotel_offers"), failed),
    ):
        assert not worker_failure(ctx, seq)
