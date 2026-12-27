"""合成遗漏与原工具对照。两组均用独立会话，结果只核实请求写入。"""

from datetime import date

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.domain.travel_request import ConversationRequestPatch, RequestPatch, pace_of
from backend.services.sessions import DemoLogin
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.evolve.intent_repair import adjacent, execute_update
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.travel.test_ask_and_select import finish, run_of

pytestmark = pytest.mark.integration


def test_form_protection_and_same_day_reuse_original_executor(postgres_url: URL) -> None:
    async def exercise(business: DatabaseEvaluation) -> None:
        travel = business.travel
        previous_clock = travel.today
        travel.today = lambda: date(2026, 11, 1)
        try:
            for variant in ("single_day", "party", "repeated_age"):
                correction = variant != "single_day"
                for apply in (False, True):
                    user = await business.sessions.create_demo_user(DemoLogin())
                    session = await business.sessions.new_session(user.user_id)
                    root = RunContext(user.user_id, session.session_id)
                    if correction:
                        seed = dict(
                            city="京都",
                            adults=2,
                            child_ages=[10],
                            transport="transit",
                            start_date="2026-11-24",
                            end_date="2026-11-24",
                        )
                        text = (
                            "改成三个大人加一个 10 岁孩子，全程出租车。"
                            "一定去清水寺，麻烦排一天给我看。"
                        )
                        fields: dict[str, object] = dict(adults=3, transport="taxi")
                        if variant == "repeated_age":
                            fields["child_ages"] = [10]
                    else:
                        seed = dict(city="札幌")
                        text = (
                            "12月2日，三位成人没有小朋友，大通公园必须去，"
                            "打车、慢节奏。就按这个排给他们看。"
                        )
                        fields = dict(adults=3, transport="taxi", start_date="2026-12-02")
                    current = (
                        await travel.patch_request(
                            root, RequestPatch.model_validate(dict(expected_revision=0, set=seed))
                        )
                    ).request
                    if not correction:
                        first = await run_of(
                            travel, root, "带爸妈去札幌逛一天，想喝茶再去大通公园，别整一长串打卡。"
                        )
                        await finish(travel, first)
                    run = await run_of(travel, root, text)
                    if not correction:
                        prior = await adjacent(travel, run)
                        assert prior and prior.origin == first
                    actor = ConversationRequestPatch.model_validate(
                        dict(expected_revision=current.revision, set=fields)
                    )
                    executor = TravelToolExecutor(travel)
                    checked = await execute_update(executor, run, actor, enabled=apply)
                    assert checked.applied is apply
                    assert checked.verified is apply
                    assert checked.proposed is True
                    result = checked.result
                    assert result.code is None
                    after = await travel.read_request(run)
                    assert after.revision == result.data["request_revision"]
                    assert checked.actual == after
                    if correction:
                        assert after.child_ages == (10,)
                        assert (after.adults, after.transport) == (
                            (3, "taxi") if apply else (2, "transit")
                        )
                        skipped = result.data["skipped_fields"]
                        assert isinstance(skipped, (list, tuple))
                        assert set(skipped) == (set() if apply else set(fields))
                    else:
                        assert after.start_date == date(2026, 12, 2)
                        assert after.end_date == (after.start_date if apply else None)
                        assert pace_of(after) == ("慢节奏" if apply else None)
                    await finish(travel, run)
        finally:
            travel.today = previous_clock

    in_eval_db(postgres_url, exercise)


def test_a_failed_turn_or_memory_clear_prevents_carryover(postgres_url: URL) -> None:
    from datetime import UTC, datetime

    from backend.domain.execution import RuntimeOutcome
    from backend.persistence import runs, sessions
    from backend.services.common import transaction

    async def exercise(business: DatabaseEvaluation) -> None:
        travel = business.travel
        for cleared in (False, True):
            user = await business.sessions.create_demo_user(DemoLogin())
            session = await business.sessions.new_session(user.user_id)
            root = RunContext(user.user_id, session.session_id)
            prior = await run_of(travel, root, "去大阪玩一天。")
            await finish(travel, prior)
            if cleared:
                async with transaction(travel.database) as db:
                    owner = await sessions.get_user(db, user.user_id, lock=True)
                    assert owner
                    owner.memory_forgotten_at = datetime.now(UTC)
            else:
                failed = await run_of(travel, root, "改去东京。")
                async with transaction(travel.database) as db:
                    await runs.finish(db, failed, RuntimeOutcome(code="provider_error"))
            now = await run_of(travel, root, "12月2日，麻烦安排。")
            assert await adjacent(travel, now) is None
            await finish(travel, now)

    in_eval_db(postgres_url, exercise)
