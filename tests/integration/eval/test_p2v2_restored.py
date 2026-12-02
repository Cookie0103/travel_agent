"""用真实产品服务验证 v2.1 恢复使用的换城和跨会话题。"""

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import URL

from backend.agent.fixture_runtime import FixtureRuntime
from backend.domain.execution import RunContext
from backend.domain.memory import MemoryOperation, MemoryProposal
from backend.services.memory import MemoryService
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.phase2_split import frozen_cases
from eval.v3.run import TrialConfig, run_all
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.eval.test_p2v2_solvability import (
    CallTool,
    ScriptedAgent,
    check_outcomes,
    show_hotels,
    verify_draft_flow,
)

pytestmark = pytest.mark.integration


class ChangeCityAgent(ScriptedAgent):
    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        if prompt != self.case.user_script[6].say:
            return await super().turn(executor, context, prompt, call)
        request = await executor.travel.read_request(context)
        updated = await call(
            "update_travel_request",
            {
                "expected_revision": request.revision,
                "set": {"city": "大阪"},
                "explicit_fields": ["city"],
            },
        )
        changed = updated.data["changed_fields"]
        assert isinstance(changed, tuple | list) and "city" in changed, updated
        return await show_hotels(int(str(updated.data["request_revision"])), self.category, call)


@dataclass
class RememberTransportAgent(ScriptedAgent):
    memory_session: UUID | None = None

    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        if prompt == self.case.user_script[0].say:
            self.memory_session = context.session_id
            cards = await MemoryService(executor.travel.database).propose(
                context,
                MemoryProposal(
                    ops=(MemoryOperation(op="ADD", key="transport", value="walk", quote=prompt),)
                ),
            )
            assert len(cards) == 1 and cards[0]["kind"] == "memory_confirm", cards
            return "请确认是否长期记住步行偏好。"
        if context.session_id == self.memory_session:
            return "已记住步行偏好。"
        if prompt != self.case.user_script[3].say:
            return await super().turn(executor, context, prompt, call)

        request = await executor.travel.read_request(context)
        today = executor.travel.travel_today()
        assert today == date(2026, 10, 24)
        period = re.search(r"(\d+)月(\d+)日到(\d+)日", prompt)
        assert period is not None
        month, first_day, last_day = map(int, period.groups())
        fields = {
            "city": "奈良",
            "start_date": date(today.year, month, first_day).isoformat(),
            "end_date": date(today.year, month, last_day).isoformat(),
            "adults": 1,
            "rooms": 1,
            "child_ages": [],
            "hard_constraints": ["节奏：标准"],
        }
        updated = await call(
            "update_travel_request",
            {"expected_revision": request.revision, "set": fields, "explicit_fields": list(fields)},
        )
        await call(
            "update_conversation_state",
            {"expected_revision": updated.data["request_revision"], "goals": ["itinerary"]},
        )
        return "请确认出行条件。"


@pytest.mark.parametrize(
    ("case_id", "agent"),
    [("rf-mid-01-a", ChangeCityAgent), ("rf-mem-01-b", RememberTransportAgent)],
)
def test_restored_cases_pass_all_hard_checks(
    postgres_url: URL, tmp_path: Path, case_id: str, agent: type[ScriptedAgent]
) -> None:
    case = next(case for case in frozen_cases("reflection") if case.case_id == case_id)
    config = TrialConfig(
        False,
        False,
        tmp_path,
        {
            "profile": "offline",
            "git_sha": "integration",
            "run_name": tmp_path.name,
            "trial_group": "p2v2-restored",
        },
    )

    async def exercise(business: DatabaseEvaluation) -> None:
        fixture = agent(case, True)
        rows: list[dict[str, object]] = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(FixtureRuntime, "execute", fixture.handler())
            assert (
                await run_all(business, [case], 1, config, max_cny=None, on_row=rows.append) is None
            )
        assert not fixture.errors, fixture.errors
        (row,) = rows
        assert row["infra_error"] is None and row["step_unavailable"] is None, row
        assert {outcome for outcome in check_outcomes(row).values()} == {"pass"}, row["checks"]
        assert row["success"] is True, row
        verify_draft_flow(fixture.events, row)
        if case_id == "rf-mem-01-b":
            transcript = (tmp_path / str(row["transcript_path"])).read_text(encoding="utf-8")
            state = json.loads(transcript.rpartition("\n## 服务器状态\n")[2])
            assert state["request"]["start_date"] == "2026-11-21"
            assert state["request"]["end_date"] == "2026-11-23"

    in_eval_db(postgres_url, exercise)
