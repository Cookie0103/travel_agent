"""晚餐替换通过真实的拉面地点证据与局部修改检查。"""

from pathlib import Path

import pytest
from sqlalchemy import URL

from backend.agent.fixture_runtime import FixtureRuntime
from backend.domain.catalog import Place
from backend.domain.execution import RunContext
from backend.domain.plans import PlanDraft
from backend.persistence import plans
from backend.services.common import transaction
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.phase2_split import frozen_cases
from eval.v3.run import TrialConfig, run_all
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.eval.test_p2v2_solvability import (
    CallTool,
    ScriptedAgent,
    check_outcomes,
    stage,
)

pytestmark = pytest.mark.integration


class DinnerAgent(ScriptedAgent):
    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        request = await executor.travel.read_request(context)
        state = await executor.travel.business_context(context)
        if not state.get("selected_hotel_stays"):
            return await super().turn(executor, context, prompt, call)
        change = prompt == self.case.user_script[6].say
        if not state.get("pending_draft") or change:
            await stage(
                executor,
                context,
                request,
                call,
                self.category,
                change,
                edit_day=3,
                edit_hour=18,
                replacement="拉面",
            )
        if change:
            async with transaction(executor.travel.database) as db:
                row = await plans.latest_draft(db, context)
                assert row is not None
                draft = PlanDraft.model_validate(row.payload)
            dinner = next(item for item in draft.content.items if item.start.hour == 18)
            (place,) = await executor.travel.resolve_evidence(context, (dinner.place_evidence_id,))
            assert "拉面" in Place.model_validate(place.value).name
        return "晚餐地点已排入草稿。"


def test_fukuoka_ramen_edit_uses_verified_dinner(
    postgres_url: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = next(c for c in frozen_cases("reflection") if c.case_id == "rf-loc-01-b")
    agent = DinnerAgent(case, True)
    config = TrialConfig(
        False,
        False,
        tmp_path,
        {
            "profile": "offline",
            "git_sha": "integration",
            "run_name": tmp_path.name,
            "trial_group": "ramen",
        },
    )
    monkeypatch.setattr(FixtureRuntime, "execute", agent.handler())

    async def exercise(business: DatabaseEvaluation) -> None:
        rows: list[dict[str, object]] = []
        assert await run_all(business, [case], 1, config, max_cny=None, on_row=rows.append) is None
        assert not agent.errors, agent.errors
        assert rows[0]["success"] is True, check_outcomes(rows[0])
        assert check_outcomes(rows[0])["only-target-part-changed"] == "pass"

    in_eval_db(postgres_url, exercise)
