"""P-337 同一会话多轮提交，检验实际事务、重放和撤回。"""

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.services.sessions import DemoLogin
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from scripts.live.triangle import monthly_policy
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.user_turn import start_turn

pytestmark = pytest.mark.integration


def test_visit_explicit_preservation_and_withdrawal(postgres_url: URL) -> None:
    policy = monthly_policy()
    label = "必去：清水寺"
    room = "房型：禁烟"

    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        session = await b.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)

        async def submit(text: str, args: dict[str, object], expected: tuple[str, ...]) -> None:
            turn = await start_turn(b.travel, root, text)
            for _ in range(2):
                tools = TravelToolExecutor(b.travel)
                tools.configure_skills(policy, evaluation=True)
                result = await tools.execute(turn, "update_travel_request", args)
                assert result.code is None, result
                state = await b.travel.read_request(turn)
                assert set(state.hard_constraints) == set(expected)
                assert state.revision == int(str(args["expected_revision"])) + 1

        await submit(
            "不想太赶，清水寺必去。",
            {"expected_revision": 0, "set": {"adults": 2}},
            (label,),
        )
        await submit(
            "只换酒店，景点不变。",
            {
                "expected_revision": 1,
                "set": {"hard_constraints": [room]},
                "explicit_fields": ["hard_constraints"],
                "remove_hard_constraints": [label],
            },
            (room, label),
        )
        await submit(
            "取消清水寺。",
            {
                "expected_revision": 2,
                "set": {"hard_constraints": [room, label]},
                "explicit_fields": ["hard_constraints"],
                "remove_hard_constraints": [label],
            },
            (room,),
        )

    in_eval_db(postgres_url, exercise)
