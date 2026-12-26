"""在真正的隔离库中核对补丁落库、拒绝误写与重放。"""

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.services.sessions import DemoLogin
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.evolve.party import learn
from scripts.live.edit_program import candidate
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.user_turn import start_turn

pytestmark = pytest.mark.integration


def test_party_retry_and_ambiguity(postgres_url: URL) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for text, empty, expected in (
            ("大阪两晚，带着6岁的孩子。", False, (6,)),
            ("两个成人带一个六岁小孩，一间。", True, None),
            ("两个成人，孩子年龄待定。", True, None),
            ("这份报价，不含儿童。", False, None),
            ("朋友一家，带着6岁的孩子。我们去大阪。", False, None),
        ):
            session = await b.sessions.new_session(user.user_id)
            context = await start_turn(b.travel, RunContext(user.user_id, session.session_id), text)
            args = {
                "expected_revision": 0,
                "set": {"adults": 2, **({"child_ages": []} if empty else {})},
            }
            for _ in range(2):
                tools = TravelToolExecutor(b.travel)
                tools.configure_skills(
                    SkillConfig(edit_recovery=candidate(), party_actions=learn()), evaluation=True
                )
                result = await tools.execute(context, "update_travel_request", args)
                assert result.code is None, result
                state = await b.travel.read_request(context)
                assert state.revision == 1 and state.adults == 2 and state.child_ages == expected

    in_eval_db(postgres_url, exercise)


def test_same_actor_control_and_treatment_keep_earlier_commitments(postgres_url: URL) -> None:
    from scripts.live.triangle import treatment

    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for cfg in (SkillConfig(), treatment()):
            session = await b.sessions.new_session(user.user_id)
            root = RunContext(user.user_id, session.session_id)
            for rev, (text, fields) in enumerate(
                [
                    ("两位成人，房型要禁烟。", {"adults": 2, "hard_constraints": ["房型：禁烟"]}),
                    ("我们去大阪，大阪城必去。", {"city": "大阪"}),
                    ("换成两间房，其他别动。", {"rooms": 2}),
                ]
            ):
                turn = await start_turn(b.travel, root, text)
                for _ in range(2):
                    tools = TravelToolExecutor(b.travel)
                    tools.configure_skills(cfg, evaluation=True)
                    result = await tools.execute(
                        turn, "update_travel_request", {"expected_revision": rev, "set": fields}
                    )
                    assert result.code is None, result
            state = await b.travel.read_request(root)
            assert state.revision == 3 and state.rooms == 2 and state.city == "大阪"
            assert "房型：禁烟" in state.hard_constraints
            assert ("必去：大阪城" in state.hard_constraints) == bool(cfg.visit_steps)

    in_eval_db(postgres_url, exercise)


def test_declared_subgroup_cannot_clear_another_travelers_age(postgres_url: URL) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for text in ("第一间房，都是成人没有小孩，第二间另外安排。", "我们俩都是成人没有小孩。"):
            session = await b.sessions.new_session(user.user_id)
            root = RunContext(user.user_id, session.session_id)
            first = await start_turn(b.travel, root, "两个成人，带着6岁的孩子。")
            tools = TravelToolExecutor(b.travel)
            result = await tools.execute(
                first,
                "update_travel_request",
                {"expected_revision": 0, "set": {"adults": 2, "child_ages": [6]}},
            )
            assert result.code is None
            assert (await b.travel.read_request(root)).child_ages == (6,)
            change = await start_turn(b.travel, root, text + "住两间房。")
            result = await TravelToolExecutor(b.travel).execute(
                change,
                "update_travel_request",
                {
                    "expected_revision": 1,
                    "set": {"child_ages": [], "rooms": 2},
                    "explicit_fields": ["child_ages"],
                },
            )
            assert result.code is None, result
            assert (await b.travel.read_request(root)).rooms == 2
            assert (await b.travel.read_request(root)).child_ages == (6,)

    in_eval_db(postgres_url, exercise)
