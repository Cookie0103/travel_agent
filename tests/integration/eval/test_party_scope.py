"""只回放已退役札幌脚本的话轮。手工注入漏字段提案，不回填模型试次。"""

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.services.sessions import DemoLogin
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.evolve.party_scope import experiment
from eval.evolve.policy import policy
from scripts.devtools.rsi_history import retired_cases
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.user_turn import start_turn

pytestmark = pytest.mark.integration


def test_same_request_preserves_the_visit_and_fills_the_missing_party(postgres_url: URL) -> None:
    candidate, report = experiment()
    assert not report["fallback"]
    case = retired_cases({"biz-plan-006"})["biz-plan-006"]
    text = case.user_script[1].say
    assert text

    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for config, expected in ((policy(), None), (candidate, ())):
            session = await b.sessions.new_session(user.user_id)
            turn = await start_turn(b.travel, RunContext(user.user_id, session.session_id), text)
            for _ in range(2):
                tools = TravelToolExecutor(b.travel)
                tools.configure_skills(config, evaluation=True)
                result = await tools.execute(
                    turn, "update_travel_request", {"expected_revision": 0, "set": {"adults": 3}}
                )
                assert result.code is None, result
                state = await b.travel.read_request(turn)
                assert state.adults == 3 and state.child_ages == expected
                assert "必去：大通公园" in state.hard_constraints
                assert state.revision == 1

    in_eval_db(postgres_url, exercise)


def test_candidate_leaves_disputed_party_unknown(postgres_url: URL) -> None:
    candidate, report = experiment()
    assert not report["fallback"]

    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for text in (
            "三位成人没有小朋友，另带一个婴儿。就按这个排给他们看。",
            "朋友说三位成人没有小朋友。就按这个排给他们看。",
            "两位成人没有小朋友。就按这个排给他们看。",
        ):
            session = await b.sessions.new_session(user.user_id)
            turn = await start_turn(b.travel, RunContext(user.user_id, session.session_id), text)
            tools = TravelToolExecutor(b.travel)
            tools.configure_skills(candidate, evaluation=True)
            result = await tools.execute(
                turn, "update_travel_request", {"expected_revision": 0, "set": {"adults": 3}}
            )
            assert result.code is None, result
            state = await b.travel.read_request(turn)
            assert state.child_ages is None

    in_eval_db(postgres_url, exercise)
