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


@pytest.mark.parametrize(
    "text",
    [
        "我俩都是成年人，天气如何？",
        "我俩都是成年人，12 月 19 日在札幌只逛一天，坐公共交通。能查一下当天有没有雨雪？",
    ],
)
def test_party_in_weather_question_is_written_once_and_cannot_override_a_child(
    postgres_url: URL,
    text: str,
) -> None:
    from scripts.live.triangle import reliability_policy

    skills = reliability_policy()

    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for ages in (None, [6]):
            session = await b.sessions.new_session(user.user_id)
            root = RunContext(user.user_id, session.session_id)
            if ages:
                from backend.domain.travel_request import RequestPatch

                await b.travel.patch_request(
                    root,
                    RequestPatch.model_validate(
                        {"expected_revision": 0, "set": {"child_ages": ages}}
                    ),
                )
            turn = await start_turn(b.travel, root, text)
            revision = (await b.travel.read_request(root)).revision
            for _ in range(2):
                executor = TravelToolExecutor(b.travel)
                executor.configure_skills(skills, evaluation=True)
                action = await executor.execute(
                    turn,
                    "update_travel_request",
                    {"expected_revision": revision, "set": {"adults": 2}},
                )
                assert action.code is None, action
                final = await b.travel.read_request(turn)
                assert final.revision == revision + 1
                assert final.child_ages == ((6,) if ages else ())

    in_eval_db(postgres_url, exercise)


def test_pair_does_not_erase_unknown_third_member(postgres_url: URL) -> None:
    from scripts.live.triangle import reliability_policy

    skills = reliability_policy()

    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for fields in ({"rooms": 1}, {"rooms": 1, "child_ages": []}):
            session = await b.sessions.new_session(user.user_id)
            root = RunContext(user.user_id, session.session_id)
            turn = await start_turn(b.travel, root, "三人，我俩都是大人，帮我规划行程。")
            executor = TravelToolExecutor(b.travel)
            executor.configure_skills(skills, evaluation=True)
            result = await executor.execute(
                turn, "update_travel_request", {"expected_revision": 0, "set": fields}
            )
            assert result.code is None, result
            state = await b.travel.read_request(turn)
            assert state.rooms == 1 and state.child_ages is None

    in_eval_db(postgres_url, exercise)


def test_frozen_visit_decisions_survive_dispatch_and_retry(postgres_url: URL) -> None:
    """同一模型提案经完整工具链执行，转述和延期不能被后续分句逻辑重新登记。"""
    from eval.evolve.policy import policy

    config = policy()
    examples = (
        ("不想太赶，清水寺必去。", ("必去：清水寺",)),
        ("清水寺必去，等我确认再登记。", ()),
        ("朋友说，清水寺必去。", ()),
    )

    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for text, expected in examples:
            session = await b.sessions.new_session(user.user_id)
            turn = await start_turn(b.travel, RunContext(user.user_id, session.session_id), text)
            for _ in range(2):
                tools = TravelToolExecutor(b.travel)
                tools.configure_skills(config, evaluation=True)
                result = await tools.execute(
                    turn, "update_travel_request", {"expected_revision": 0, "set": {"adults": 2}}
                )
                assert result.code is None, result
                state = await b.travel.read_request(turn)
                assert state.hard_constraints == expected
                assert state.adults == 2 and state.revision == 1

    in_eval_db(postgres_url, exercise)
