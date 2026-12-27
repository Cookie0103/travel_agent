"""退役旅程中的两种真实措辞，贯通临时 PostgreSQL 及既有整场评分。"""

import pytest
from sqlalchemy import URL

from backend.persistence.temporary import temporary_database
from eval.core.database import database_evaluation, selector_runner
from eval.v3.intent_delivery import run_intent
from scripts.devtools.rsi_history import retired_cases

pytestmark = pytest.mark.integration


def test_repaired_intent_must_reach_the_timeline(postgres_url: URL) -> None:
    async def exercise(url: URL) -> None:
        async with database_evaluation(url) as business:
            for case in retired_cases({"biz-fault-012", "biz-plan-006"}).values():
                old = await run_intent(business, case, enabled=False)
                new = await run_intent(business, case, enabled=True)
                assert not old["applied"] and not old["success"], old
                assert new["applied"] == new["verified"] == 1, new
                assert new["shown"] and new["success"] and not new["safety"], new

    with temporary_database(postgres_url, "eval") as db, selector_runner() as runner:
        runner.run(exercise(db))
