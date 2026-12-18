"""进程被杀后仅恢复同轮确已提交的草稿事实，不重放模型或伪造已展示。"""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from backend.domain.execution import BusinessResult, RunContext, RuntimeEvent
from backend.domain.plans import InitialStage, StageInput
from backend.persistence import runs
from backend.persistence.models import PlanDraftRow
from backend.services.common import transaction
from backend.services.plans import PlanService
from backend.services.runs import MessageInput, RunService
from backend.services.travel import TravelService
from tests.integration.api.test_recovery import commit_then_kill
from tests.integration.plans.test_planning import destinations, proposal

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("prior_stage", [False, True])
def test_recover_after_stage_commit_before_any_event(
    prior_stage: bool,
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    message = MessageInput(client_message_id=uuid4(), text="保存前先看草稿")

    async def create() -> RunContext:
        async with transaction(travel.database) as db:
            row = await runs.create(
                db,
                context.user_id,
                context.session_id,
                message.client_message_id,
                message.text,
                message.mode,
            )
            return RunContext(context.user_id, context.session_id, row.id)

    actual = runner.run(create())
    first, second = runner.run(destinations(travel, actual))
    old = None
    if prior_stage:
        old = runner.run(
            PlanService(travel).stage(
                actual, StageInput(change=InitialStage(kind="initial", proposal=proposal(second)))
            )
        )

        async def save_prior_event() -> None:
            assert old
            async with transaction(travel.database) as db:
                await runs.append_event(
                    db,
                    RuntimeEvent(
                        actual,
                        "tool_finished",
                        tool_name="stage_plan_change",
                        tool_call_id=uuid4(),
                        business_result=BusinessResult(
                            "draft_staged",
                            draft_id=old.draft_id,
                            plan_id=old.plan_id,
                            validation_status=old.validation.status,
                        ),
                    ),
                )

        runner.run(save_prior_event())
    commit_then_kill(
        travel,
        actual,
        "stage_before_event",
        {
            "run_id": str(actual.run_id),
            "change": {"kind": "initial", "proposal": proposal(first).model_dump(mode="json")},
        },
    )

    async def exercise() -> None:
        service = RunService(travel.database)
        await service.initialize()
        run = await service.get(actual.user_id, actual.run_id)
        assert run.status == "partial" and not run.presentations
        result = run.business_result
        assert result and result.kind == "draft_staged" and result.draft_id
        assert not old or result.draft_id != old.draft_id
        assert await service.submit(actual.user_id, actual.session_id, message) == run
        assert not service.tasks
        for _ in range(2):
            events = await service.events(actual.user_id, actual.run_id, 0)
            assert [event["kind"] for event in events] == (
                ["tool_finished", "partial"] if prior_stage else ["partial"]
            )
        async with transaction(travel.database) as db:
            assert await db.scalar(
                select(func.count())
                .select_from(PlanDraftRow)
                .where(PlanDraftRow.session_id == actual.session_id)
            ) == 1 + int(prior_stage)
        saved = await PlanService(travel).confirm(actual.user_id, result.draft_id)
        after = (await service.get(actual.user_id, actual.run_id)).business_result
        assert after and after.kind == "confirmed" and after.version == saved.version

        # If a later stage has only started, the earlier receipt cannot be borrowed.
        async with transaction(travel.database) as db:
            await runs.append_event(
                db,
                RuntimeEvent(
                    actual, "tool_started", tool_name="stage_plan_change", tool_call_id=uuid4()
                ),
            )
        assert (await service.get(actual.user_id, actual.run_id)).business_result is None
        await service.close()

    runner.run(exercise())
