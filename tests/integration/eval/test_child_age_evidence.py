"""模型只能登记有用户原话依据的儿童年龄，未确认年龄仍须说明。"""

from typing import Any

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.services.sessions import DemoLogin
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.user_turn import start_turn

pytestmark = pytest.mark.integration


def test_block_age_guess_without_losing_city_or_preventing_clarification(postgres_url: URL) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for explicit in (False, True):
            session = await b.sessions.new_session(user.user_id)
            root = RunContext(user.user_id, session.session_id)
            turn = await start_turn(
                b.travel, root, "我们一家三口去大阪，孩子还小，12月18号起住两晚。"
            )
            args: dict[str, Any] = {
                "expected_revision": 0,
                "set": {"city": "大阪", "child_ages": [5]},
                "explicit_fields": ["child_ages"] if explicit else [],
            }
            for _ in range(2):
                result = await TravelToolExecutor(b.travel).execute(
                    turn, "update_travel_request", args
                )
                state = await b.travel.read_request(root)
                assert result.code is None and state.child_ages is None and state.city == "大阪"
                missing = result.data["hotel_requirements"]
                assert isinstance(missing, (tuple, list)) and "child_ages" in missing
                assert tuple(missing) == state.hotel_requirements() and result.warnings
                assert state.revision == 1
            turn = await start_turn(b.travel, root, "孩子的年龄我补充一下：2岁。")
            updated = await TravelToolExecutor(b.travel).execute(
                turn, "update_travel_request", {"expected_revision": 1, "set": {"child_ages": [2]}}
            )
            assert updated.code is None
            assert (await b.travel.read_request(root)).child_ages == (2,)
            turn = await start_turn(b.travel, root, "再看一下酒店，预算每晚5千。")
            r = await TravelToolExecutor(b.travel).execute(
                turn, "update_travel_request", {"expected_revision": 2, "set": {"child_ages": [5]}}
            )
            assert r.code is None and r.warnings
            assert (await b.travel.read_request(root)).child_ages == (2,)

    in_eval_db(postgres_url, exercise)


def test_age_update_requires_a_full_party_in_the_database(postgres_url: URL) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        session = await b.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)
        for text, ages, wanted in (
            ("孩子还小，酒店说满5岁才收费", [5], None),
            ("两个孩子，分别7岁和8岁。", [7, 8], (7, 8)),
            ("两个孩子，大的已满5岁，小的年龄待确认", [5], (7, 8)),
            ("其中一个孩子5岁。", [5], (7, 8)),
            ("不要清除孩子年龄，其他照旧", None, (7, 8)),
            ("预算不限，孩子年龄照旧", None, (7, 8)),
            ("大的5岁。", [5], (7, 8)),
            ("只改住宿预算，其他都照旧", None, (7, 8)),
            ("刚才说错了，两个孩子都5岁。", [5, 5], (5, 5)),
            ("请清除孩子年龄，待确认。", None, None),
        ):
            turn = await start_turn(b.travel, root, text)
            old = await b.travel.read_request(root)
            patch: dict[str, Any] = {
                "expected_revision": old.revision,
                "explicit_fields": ["child_ages"],
            }
            if ages is None:
                patch["clear"] = ["child_ages"]
            else:
                patch["set"] = {"child_ages": ages}
            result = await TravelToolExecutor(b.travel).execute(
                turn, "update_travel_request", patch
            )
            assert result.code is None
            after = await b.travel.read_request(root)
            assert after.child_ages == wanted, text
            if old.child_ages == wanted:
                assert result.warnings and old.revision == after.revision
            else:
                assert not result.warnings and old.revision + 1 == after.revision

    in_eval_db(postgres_url, exercise)
