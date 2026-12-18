import pytest
from sqlalchemy import URL

from backend.persistence.temporary import temporary_database
from eval.core.database import database_evaluation, selector_runner
from scripts.live.fortnight import reconstruct, snapshot

pytestmark = pytest.mark.integration


def test_unfinished_goal_has_no_fake_reply_or_reservation(postgres_url: URL) -> None:
    with temporary_database(postgres_url, "eval") as base, selector_runner() as runner:
        ctx = runner.run(reconstruct(base))

        async def check() -> None:
            async with database_evaluation(base) as business:
                state = await business.travel.business_context(ctx)
                assert state.get("requires_hotel_selection")
                assert not state["bookings"]
                record = await snapshot(business, ctx)
                assert not record["quotes"] and not record["picks"]

        runner.run(check())
