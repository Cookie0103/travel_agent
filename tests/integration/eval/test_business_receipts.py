"""真实 PostgreSQL 加合成供应，验证实际空结果、自动重试的事件形状。"""

from pathlib import Path

import pytest
from sqlalchemy import URL

from backend.agent.fixture_runtime import FixtureRuntime
from backend.domain.execution import RunContext
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.cases import V3Case
from eval.v3.run import TrialConfig, run_all
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.eval.test_p2v2_solvability import CallTool, ScriptedAgent

pytestmark = pytest.mark.integration


class Probe(ScriptedAgent):
    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        revision = (await executor.travel.read_request(context)).revision
        await call("search_hotel_offers", {"expected_revision": revision, "limit": 6})
        await call("search_places", {"city": "大阪", "query": "博物馆", "limit": 6})
        return "已查询。"


def test_effective_injection_is_visible_on_the_required_tool(
    postgres_url: URL, tmp_path: Path
) -> None:
    async def exercise(business: DatabaseEvaluation) -> None:
        for fault, signal in (
            ("empty", "empty"),
            ("timeout-ok", "timeout"),
            ("429-ok", "rate_limited"),
        ):
            tools = ["search_hotel_offers", "search_places"]
            case = V3Case.model_validate(
                dict(
                    case_id=f"probe-{fault}",
                    seed_id="probe",
                    category="fault",
                    title="故障回执",
                    setup={
                        "request": {
                            "city": "大阪",
                            "adults": 1,
                            "child_ages": [],
                            "start_date": "2026-11-26",
                            "end_date": "2026-11-28",
                            "rooms": 1,
                            "lodging_budget": {
                                "amount": {"upper": 15000},
                                "currency": "JPY",
                                "basis": "per_room_night",
                            },
                            "hard_constraints": ["住宿：无要求", "吸烟：无要求", "床型：无要求"],
                        }
                    },
                    fault=fault,
                    user_script=[{"say": "查住宿和博物馆。"}],
                    rubric=[dict(id=f"r{i}", q="服务可用吗") for i in range(3)],
                    hard_checks=[
                        dict(type="turn_tool", id=name, called=[name], receipt=signal)
                        for name in tools
                    ],
                )
            )
            fixture = Probe(case, True)
            config = TrialConfig(
                False,
                False,
                tmp_path,
                dict(profile="offline", git_sha="test", run_name="probe", trial_group="probe"),
            )
            rows: list[dict[str, object]] = []
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(FixtureRuntime, "execute", fixture.handler())
                assert (
                    await run_all(business, [case], 1, config, max_cny=None, on_row=rows.append)
                    is None
                )
            assert not fixture.errors
            assert rows[0]["success"], (
                fault,
                rows[0]["checks"],
                [
                    (e.tool_name, e.result_empty, e.code, e.external)
                    for e in fixture.events
                    if e.kind == "tool_finished"
                ],
            )

    in_eval_db(postgres_url, exercise)
