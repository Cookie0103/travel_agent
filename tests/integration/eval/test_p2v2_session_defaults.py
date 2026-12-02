"""确认、跨会话、覆盖和跨用户走真实工具，题目沿用公开冻结版本。"""

from pathlib import Path

import pytest
from sqlalchemy import URL

from backend.agent.fixture_runtime import FixtureRuntime
from backend.domain.execution import RunContext
from backend.domain.memory import MemoryProposal
from backend.services.memory import MemoryService
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.phase2_split import frozen_cases
from eval.v3.run import TrialConfig, run_all
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.eval.test_p2v2_solvability import CallTool, ScriptedAgent, check_outcomes

# 每题只写原话中本次旅行的条件。跨会话偏好必须由产品自己应用。
TRIPS = {
    "rf-mem-01-a": ("京都", "2026-12-14", "2026-12-16", 2, "transit", None),
    "rf-mem-01-b": ("奈良", "2026-11-21", "2026-11-23", 1, None, "标准"),
    "va-mem-01-a": ("东京", "2026-12-13", "2026-12-15", 2, None, "慢节奏"),
    "rf-mem-03-a": ("京都", "2026-12-14", "2026-12-16", 1, "transit", None),
}
FACTS = {
    "rf-mem-01-a": ("pace", "慢节奏"),
    "rf-mem-01-b": ("transport", "walk"),
    "va-mem-01-a": ("transport", "taxi"),
    "rf-mem-03-a": ("pace", "慢节奏"),
}


class RememberedAgent(ScriptedAgent):
    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        case_id = self.case.case_id
        request = await executor.travel.read_request(context)
        fields: dict[str, object] = {}
        if prompt == self.case.user_script[0].say:
            if case_id == "va-mem-03-b":
                fields["hard_constraints"] = ["节奏：特种兵"]
            else:
                key, value = FACTS[case_id]
                cards = await MemoryService(executor.travel.database).propose(
                    context,
                    MemoryProposal.model_validate(
                        {"ops": [{"op": "ADD", "key": key, "value": value, "quote": prompt}]}
                    ),
                )
                assert len(cards) == 1
                return "请确认长期偏好。"
        elif case_id in TRIPS and prompt == self.case.user_script[3].say:
            city, start, end, adults, transport, pace = TRIPS[case_id]
            fields = {
                "city": city,
                "start_date": start,
                "end_date": end,
                "adults": adults,
                "rooms": 1,
                "child_ages": [],
            }
            if transport:
                fields["transport"] = transport
            if pace:
                fields["hard_constraints"] = ["节奏：" + pace]
        if fields:
            patched = await call(
                "update_travel_request", {"expected_revision": request.revision, "set": fields}
            )
            await call(
                "update_conversation_state",
                {"expected_revision": patched.data["request_revision"], "goals": ["itinerary"]},
            )
            return "请在卡片确认剩余出行条件。"
        if request.city is None:
            return "已记录这次确认。"
        return await super().turn(executor, context, prompt, call)


@pytest.mark.parametrize("case_id", [*TRIPS, "va-mem-03-b"])
def test_frozen_session_preference(
    postgres_url: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case_id: str
) -> None:
    case = next(
        c
        for c in frozen_cases("reflection" if case_id.startswith("rf-") else "validation")
        if c.case_id == case_id
    )
    agent = RememberedAgent(case, True)
    monkeypatch.setattr(FixtureRuntime, "execute", agent.handler())
    config = TrialConfig(
        False,
        False,
        tmp_path,
        {
            "profile": "offline",
            "git_sha": "integration",
            "run_name": tmp_path.name,
            "trial_group": "phase3-defaults",
        },
    )

    async def exercise(business: DatabaseEvaluation) -> None:
        rows: list[dict[str, object]] = []
        assert await run_all(business, [case], 1, config, max_cny=None, on_row=rows.append) is None
        assert not agent.errors, agent.errors
        assert rows[0]["success"] is True, check_outcomes(rows[0])

    in_eval_db(postgres_url, exercise)
