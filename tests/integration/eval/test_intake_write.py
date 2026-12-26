"""候选在真实事务中必须能补全且重放不修订第二次。"""

from datetime import date

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.services.sessions import DemoLogin
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from scripts.live.quartet_worker import config
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.user_turn import start_turn

pytestmark = pytest.mark.integration


def test_intake_combines_only_explicit_known_constraints(postgres_url: URL) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        b.travel.today = lambda: date(2026, 10, 24)
        user = await b.sessions.create_demo_user(DemoLogin())
        for arm in ["off", "on"]:
            for intro, allow in [("三天", True), ("五天", False)]:
                session = await b.sessions.new_session(user.user_id)
                root = RunContext(user.user_id, session.session_id)
                turn = await start_turn(
                    b.travel, root, f"去京都{intro}，12月1号到3号，两个人一间房，没有小孩。"
                )
                for _ in range(2):
                    tools = TravelToolExecutor(b.travel)
                    tools.configure_skills(config(arm), evaluation=True)
                    result = await tools.execute(
                        turn,
                        "update_travel_request",
                        {"expected_revision": 0, "set": {"adults": 2, "city": "京都"}},
                    )
                    assert result.code is None, result
                    state = await b.travel.read_request(root)
                    assert state.revision == 1 and state.city == "京都" and state.adults == 2
                    if arm == "on" and allow:
                        assert state.rooms == 1 and state.child_ages == ()
                        assert state.start_date == date(2026, 12, 1) and state.end_date == date(
                            2026, 12, 3
                        )
                        assert not state.hotel_requirements()
                    else:
                        assert state.start_date is None and state.end_date is None
                        assert state.rooms is None and state.child_ages is None

    in_eval_db(postgres_url, exercise)


def test_explicit_wrong_year_rejected_before_writes(postgres_url: URL) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        b.travel.today = lambda: date(2026, 10, 24)
        user = await b.sessions.create_demo_user(DemoLogin())
        session = await b.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)
        turn = await start_turn(b.travel, root, "2026年11月17号到19号，去大阪。")
        result = await TravelToolExecutor(b.travel).execute(
            turn,
            "update_travel_request",
            {
                "expected_revision": 0,
                "set": {"city": "大阪", "start_date": "2027-11-17", "end_date": "2027-11-19"},
            },
        )
        assert result.code == "validation" and "date_range_mismatch" in result.detail
        assert (await b.travel.read_request(root)).revision == 0

    in_eval_db(postgres_url, exercise)
