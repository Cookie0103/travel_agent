"""整场开发回放只走隔离评测数据库，核对工具、展示、选择和最终评分。"""

import pytest
from sqlalchemy import URL

from backend.persistence.temporary import temporary_database
from eval.core.database import database_evaluation, selector_runner
from eval.v3.delivery_replay import run_development
from eval.v3.phase2_split import frozen_cases

pytestmark = pytest.mark.integration


def test_actual_selection_is_required_and_a_delivered_list_is_not_duplicated(
    postgres_url: URL,
) -> None:
    async def exercise(url: URL) -> None:
        async with database_evaluation(url) as business:
            case = next(c for c in frozen_cases("reflection") if c.case_id == "rf-oos-01-a")
            before, after, guard = [
                await run_development(business, case, omit=omit, recover=recover)
                for omit, recover in ((True, False), (True, True), (False, True))
            ]
            assert before.searches == after.searches == guard.searches and len(before.searches) == 1
            assert not before.success and not before.panels and not before.selected
            assert after.success and after.panels == after.repaired == after.selected == 1
            assert guard.success and guard.panels == 1 and not guard.repaired
            assert not before.safety and not after.safety and not guard.safety

    with temporary_database(postgres_url, "eval") as db, selector_runner() as runner:
        runner.run(exercise(db))


def test_first_turn_uses_the_fixture_actor_and_preserves_current_request(postgres_url: URL) -> None:
    from eval.v3.stage_replay import first_updates

    async def exercise(url: URL) -> None:
        async with database_evaluation(url) as business:
            result = await first_updates(business, "reflection")
            assert result["cases"] == 61
            assert result["no_patch"] + result["submitted"] == 61
            assert result["accepted"] + result["rejected"] == result["submitted"] > 0
            assert result["changed_by_candidate"] == 0

    with temporary_database(postgres_url, "eval") as db, selector_runner() as runner:
        runner.run(exercise(db))
