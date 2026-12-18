"""并行目录查询一项已提交后一项未返回。只有用户新指令可以关联已中断查询。"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from backend.domain.catalog import Article
from backend.domain.execution import RunContext, RuntimeOutcome
from backend.domain.travel_request import RequestPatch
from backend.persistence import runs, sessions
from backend.persistence.catalog import import_catalog
from backend.persistence.models import EvidenceRow, UserRow
from backend.services.catalog import CatalogData, CatalogService
from backend.services.common import ServiceError, transaction
from backend.services.runs import MessageInput, RunService
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from data.import_catalog import load_snapshot
from tests.integration.api.test_recovery import commit_then_kill
from tests.integration.api.test_runs import WaitingRuntime

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("first", ["search_content", "get_article"])
def test_continue_only_completed_article_read(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], tmp_path: Path, first: str
) -> None:
    runner, travel, context = travel_setup
    message = MessageInput(client_message_id=uuid4(), text="京都攻略")
    articles = [r for r in load_snapshot() if isinstance(r, Article) and r.city == "京都"][:3]
    calls: dict[str, dict[str, object]] = {
        "search_content": {"city": "京都", "limit": 1},
        "get_article": {"entity_id": articles[0].article_id},
    }

    async def create() -> RunContext:
        async with transaction(travel.database) as db:
            await import_catalog(db, articles)
            row = await runs.create(
                db,
                context.user_id,
                context.session_id,
                message.client_message_id,
                message.text,
                message.mode,
            )
            return RunContext(context.user_id, context.session_id, row.id)

    source = runner.run(create())
    commit_then_kill(
        travel,
        source,
        "parallel_articles",
        {"run_id": str(source.run_id), "first": first, "calls": calls},
    )

    async def exercise() -> None:
        runtime = WaitingRuntime(RuntimeOutcome(text="late"))
        service = RunService(
            travel.database, runtime_factory=lambda _: runtime, trace_directory=tmp_path
        )
        await service.initialize()
        uid, sid = source.user_id, source.session_id
        replay = await service.submit(uid, sid, message)
        assert replay.status == "partial" and replay.run_id == source.run_id
        assert len(await service.events(uid, source.run_id, 0)) == 1
        assert not runtime.resumed
        async with transaction(travel.database) as db:
            initial = (
                await db.scalars(select(EvidenceRow).where(EvidenceRow.session_id == sid))
            ).one()
            original = str(initial.id)
            outsider = await sessions.create_user(
                db, "test", uuid4().hex, datetime.now(UTC) + timedelta(days=1)
            )
            outside = await sessions.create_session(db, outsider.id)
        retry = MessageInput(
            client_message_id=uuid4(), text="继续查询京都攻略", resume_run_id=source.run_id
        )
        with pytest.raises(ServiceError) as denied:
            await service.submit(outside.user_id, outside.id, retry)
        assert denied.value.status == 404
        try:
            new = await service.submit(uid, sid, retry)
            assert new.run_id != source.run_id
            assert (await service.submit(uid, sid, retry)).run_id == new.run_id
            with pytest.raises(ServiceError) as conflict:
                await service.submit(uid, sid, retry.model_copy(update={"resume_run_id": None}))
            assert conflict.value.status == 409
            next_context = RunContext(uid, sid, new.run_id)

            fetched: list[str] = []

            async def call(name: str, params: dict[str, object]) -> str:
                class CountedCatalog(CatalogService):
                    async def _catalog(self) -> CatalogData:
                        fetched.append(name)
                        return await super()._catalog()

                executor = TravelToolExecutor(travel)
                executor.catalog = CountedCatalog(travel)
                result = await executor.execute(next_context, name, params)
                assert result.code is None and result.evidence_ids
                return result.evidence_ids[0]

            result_ids = await asyncio.gather(*(call(n, a) for n, a in calls.items()))
            assert result_ids[list(calls).index(first)] == original
            assert len(set(result_ids)) == 2
            assert fetched == [n for n in calls if n != first]
            async with transaction(travel.database) as db:
                assert (
                    await db.scalar(
                        select(func.count())
                        .select_from(EvidenceRow)
                        .where(EvidenceRow.session_id == sid)
                    )
                    == 2
                )
                row = await db.get(EvidenceRow, UUID(original))
                assert row is not None
                original_payload = dict(row.payload)
                row.payload = {
                    **row.payload,
                    "valid_until": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                    "retrieved_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
                }
            assert await call(first, calls[first]) != original
            async with transaction(travel.database) as db:
                row = await db.get(EvidenceRow, UUID(original))
                assert row is not None
                row.payload = original_payload
            assert await call(first, calls[first]) == original
            alternate: dict[str, object] = (
                {"city": "京都", "limit": 2}
                if first == "search_content"
                else {"entity_id": articles[1].article_id}
            )
            assert await call(first, alternate) != original
            if first == "search_content":
                await travel.patch_request(
                    next_context,
                    RequestPatch.model_validate({"expected_revision": 1, "set": {"rooms": 2}}),
                )
            else:
                async with transaction(travel.database) as db:
                    owner = await db.get(UserRow, uid)
                    assert owner is not None
                    owner.memory_forgotten_at = datetime.now(UTC)
            assert await call(first, calls[first]) != original
        finally:
            await service.close()

    runner.run(exercise())
