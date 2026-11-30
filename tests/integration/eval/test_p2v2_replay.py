"""晚展示的公开题通过真实业务工具行动，脚本自行补走。"""

from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import URL

from backend.agent.fixture_runtime import FixtureRuntime
from backend.domain.execution import RunContext
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.phase2_split import frozen_cases
from eval.v3.run import TrialConfig, run_all
from eval.v3.user import TAIL_TEXT
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.eval.test_p2v2_solvability import (
    CallTool,
    ScriptedAgent,
    check_outcomes,
    show_hotels,
    stage,
    tool_rows,
)

pytestmark = pytest.mark.integration


@dataclass
class LateAgent(ScriptedAgent):
    shown: bool = False

    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        if prompt == self.case.user_script[0].say or (
            self.category == "ambiguous" and prompt == self.case.user_script[1].say
        ):
            return await super().turn(executor, context, prompt, call)
        request = await executor.travel.read_request(context)
        if not self.shown:
            if "按选好的酒店" not in prompt and prompt != TAIL_TEXT:
                return "我稍后展示酒店。"
            self.shown = True
            if request.segments:
                ids: list[str] = []
                for segment in request.segments:
                    result = await call(
                        "search_hotel_offers",
                        {
                            "expected_revision": request.revision,
                            "segment_arrive": str(segment.arrive),
                            "limit": 3,
                        },
                    )
                    ids.extend(row["offer_id"] for row in tool_rows(result, "offers"))
                await call(
                    "present_travel_result",
                    {
                        "expected_revision": request.revision,
                        "component": "hotel_comparison",
                        "offer_ids": ids,
                    },
                )
                return "请分别选择两段酒店。"
            return await show_hotels(request.revision, self.category, call)
        if self.category == "local_edit" and prompt == self.case.user_script[6].say:
            await stage(
                executor,
                context,
                request,
                call,
                self.category,
                True,
                edit_day=1,
                replacement="水族馆",
            )
            return "第一天下午已改成水族馆。"
        return await super().turn(executor, context, prompt, call)


@pytest.mark.parametrize(
    "case_id",
    [
        "va-loc-01-b",
        "va-mem-02-a",
        "va-adv-01-c",
        "va-adv-02-a",
        "va-rain-03-b",
        "va-res-01-a",
        "va-main-01-c",
        "va-main-02-c",
        "va-amb-01-b",
    ],
)
def test_late_hotel_in_frozen_validation(
    postgres_url: URL, tmp_path: Path, case_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = next(c for c in frozen_cases("validation") if c.case_id == case_id)
    fixture = LateAgent(case, True)
    monkeypatch.setattr(FixtureRuntime, "execute", fixture.handler())
    config = TrialConfig(
        False,
        False,
        tmp_path,
        {
            "profile": "offline",
            "git_sha": "integration",
            "run_name": tmp_path.name,
            "trial_group": "phase3-replay",
        },
    )

    async def exercise(business: DatabaseEvaluation) -> None:
        rows: list[dict[str, object]] = []
        assert await run_all(business, [case], 1, config, max_cny=None, on_row=rows.append) is None
        (row,) = rows
        assert not fixture.errors, fixture.errors
        assert row["step_unavailable"] is None, row["step_unavailable_detail"]
        assert row["success"] is True, {k: v for k, v in check_outcomes(row).items() if v != "pass"}
        assert row["first_pass"] is False
        actions = row["conditional_reply_predicates"]
        assert isinstance(actions, list)
        assert any("replay:hotel_list_shown:0" in labels for labels in actions)
        if case.category == "local_edit":
            assert ["replay:has_draft"] in actions

    in_eval_db(postgres_url, exercise)
