import pytest
from sqlalchemy import URL

from backend.persistence.temporary import temporary_database
from eval.core.database import database_evaluation, selector_runner
from scripts.live.fortnight import reconstruct, snapshot, supplementary_places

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


def test_osaka_places_are_retrievable_only_with_versioned_supplement(postgres_url: URL) -> None:
    from uuid import UUID

    from backend.services.common import ServiceError
    from backend.tools.travel import TravelToolExecutor
    from data.osaka import FOLDER, MANIFEST_HASH, SOURCE, supplement

    with temporary_database(postgres_url, "eval") as base, selector_runner() as runner:
        ctx = runner.run(reconstruct(base, catalog_dir=FOLDER))

        async def check() -> None:
            async with database_evaluation(base, catalog_dir=FOLDER) as business:
                assert MANIFEST_HASH in business.data_version and len(supplement()) == 45
                executor = TravelToolExecutor(business.travel)
                result = await executor.execute(
                    ctx, "search_places", {"city": "大阪", "query": "大阪城天守閣"}
                )
                assert not result.code and not result.empty
                evidence = await business.travel.resolve_evidence(
                    ctx, [UUID(e) for e in result.evidence_ids]
                )
                assert len(evidence) == 1 and evidence[0].provider == "osaka_prefecture"
                assert evidence[0].source_ref == SOURCE and evidence[0].data_mode == "snapshot"
                assert await supplementary_places(business.sessions.database, ctx) == {
                    str(evidence[0].evidence_id): evidence[0].entity_id
                }
                assert await business.travel.read_request(ctx)
            with pytest.raises(ServiceError, match="目录"):
                async with database_evaluation(base):
                    pytest.fail("拒绝以旧版本加载新增城市的目录")

        runner.run(check())
