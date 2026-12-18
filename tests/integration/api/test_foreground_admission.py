"""真实 PG、无供应商的入口对照：拒绝不消费选择，重发不增加任务。"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL

from backend.agent.runtime import EventSink
from backend.api.app import create_app
from backend.domain.execution import RunContext, RuntimeOutcome
from backend.limits import ProbeError
from backend.persistence import runs, sessions
from backend.persistence import travel as requests
from backend.providers.claude_agent.admission import ForegroundSlots
from backend.providers.claude_agent.ledger import exclusive
from backend.services.common import ServiceError, transaction
from backend.services.runs import MessageInput, RunService
from backend.services.sessions import SessionService
from backend.services.travel import TravelService
from tests.integration.api.test_runs import WaitingRuntime
from tests.integration.api.test_sessions import login
from tests.support.runner import SELECTOR_OPTIONS

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("capacity", [1, 2, 4])
def test_full_capacity_duplicate_user_and_recovery(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], tmp_path: Path, capacity: int
) -> None:
    runner, travel, context = travel_setup
    runtime = WaitingRuntime(RuntimeOutcome(text="late"))
    slots = ForegroundSlots(tmp_path, capacity)
    service = RunService(
        travel.database,
        live_enabled=True,
        runtime_factory=lambda _: runtime,
        foreground=slots,
        trace_directory=tmp_path,
    )

    async def exercise() -> None:
        async with transaction(travel.database) as db:
            uid = context.user_id
            other = await sessions.create_session(db, uid)
            others = []
            for _ in range(capacity):
                user = await sessions.create_user(
                    db, "test", uuid4().hex, datetime.now(UTC) + timedelta(days=1)
                )
                others.append(await sessions.create_session(db, user.id))
        message = MessageInput(client_message_id=uuid4(), text="查询", mode="deepseek")
        try:
            first = others[0]
            accepted = await asyncio.gather(
                *(service.submit(first.user_id, first.id, message) for _ in range(20))
            )
            assert len({run.run_id for run in accepted}) == 1
            for item in others[1:]:
                await service.submit(item.user_id, item.id, message)
            assert slots.active == capacity
            with pytest.raises(ProbeError):
                with exclusive(slots.path):
                    pytest.fail("独立 CLI 不能并入前台批次")
            async with transaction(travel.database) as db:
                sid = (await sessions.create_session(db, first.user_id)).id
            with pytest.raises(ServiceError) as busy:
                await service.submit(first.user_id, sid, message)
            assert busy.value.status == 429
            with pytest.raises(ServiceError) as conflict:
                await service.submit(
                    first.user_id, first.id, message.model_copy(update={"text": "X"})
                )
            assert conflict.value.status == 409
            skip = MessageInput(
                client_message_id=uuid4(),
                text="先排行程",
                mode="deepseek",
                skip_hotels=True,
                expected_revision=1,
            )
            with pytest.raises(ServiceError) as overloaded:
                await service.submit(uid, context.session_id, skip)
            assert overloaded.value.status == 503
            async with transaction(travel.database) as db:
                assert await runs.by_message(db, context.session_id, skip.client_message_id) is None
                row = await requests.read_request(db, context)
                assert row and "hotel_flow" not in (row.request_details or {})
            assert len(runtime.resumed) == capacity
            await service.close()
            assert slots.active == 0
            with exclusive(slots.path), pytest.raises(ServiceError) as external:
                await service.submit(uid, context.session_id, skip)
            assert external.value.status == 503
            with pytest.raises(ServiceError) as stale:
                await service.submit(uid, other.id, skip)
            assert stale.value.status == 409 and slots.active == 0
            retried = await service.submit(uid, context.session_id, skip)
            assert retried.status == "running"
            assert (await service.submit(uid, context.session_id, skip)).run_id == retried.run_id
            with pytest.raises(ServiceError) as mismatch:
                await service.submit(
                    uid, context.session_id, skip.model_copy(update={"expected_revision": 2})
                )
            assert mismatch.value.status == 409
        finally:
            await service.close()

    runner.run(exercise())


def test_cancel_before_first_task_step_returns_capacity(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], tmp_path: Path
) -> None:
    runner, travel, context = travel_setup
    runtime = WaitingRuntime(RuntimeOutcome(text="late"))
    slots = ForegroundSlots(tmp_path)
    service = RunService(
        travel.database, live_enabled=True, runtime_factory=lambda _: runtime, foreground=slots
    )

    async def exercise() -> None:
        message = MessageInput(client_message_id=uuid4(), text="查询", mode="deepseek")
        run = await service.submit(context.user_id, context.session_id, message)
        task = service.tasks[run.run_id]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not service.tasks and not service.cancelled and slots.active == 0
        again = await service.submit(context.user_id, context.session_id, message)
        assert again.run_id == run.run_id and again.status == "partial"
        assert not runtime.resumed
        with exclusive(slots.path):
            pass
        await service.close()

    runner.run(exercise())


def test_busy_http_is_retryable_without_consuming_message(
    postgres_url: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_service = SessionService(postgres_url, demo_enabled=True)
    retry_started = Event()

    class ObservedRuntime(WaitingRuntime):
        async def execute(
            self,
            context: RunContext,
            prompt: str,
            sdk_session_id: str | None,
            emit: EventSink,
            cancelled: asyncio.Event,
        ) -> RuntimeOutcome:
            if self.resumed:
                retry_started.set()
            return await super().execute(context, prompt, sdk_session_id, emit, cancelled)

    runtime = ObservedRuntime(RuntimeOutcome(text="late"))
    service = RunService(
        sessions_service.database,
        live_enabled=True,
        runtime_factory=lambda _: runtime,
        foreground=ForegroundSlots(tmp_path),
        trace_directory=tmp_path,
    )
    monkeypatch.setattr(
        TravelService, "from_environment", lambda database, live: TravelService(database)
    )
    with TestClient(
        create_app(sessions_service, runs_service=service), backend_options=SELECTOR_OPTIONS
    ) as client:
        owner, other = login(client), login(client)

        def path(headers: dict[str, str]) -> str:
            sid = client.post("/sessions", headers=headers).json()["session_id"]
            return f"/sessions/{sid}/messages"

        original, parallel, outsider = path(owner), path(owner), path(other)
        payload = {"client_message_id": str(uuid4()), "mode": "deepseek", "text": "京都攻略"}
        run = client.post(original, headers=owner, json=payload)
        assert run.status_code == 202
        for url, headers, code, reason in (
            (parallel, owner, 429, "user_busy"),
            (outsider, other, 503, "capacity_full"),
        ):
            response = client.post(url, headers=headers, json=payload)
            assert response.status_code == code and response.json()["reason"] == reason
            assert response.headers["Retry-After"] == "2"
        run_path = "/runs/" + run.json()["run_id"]
        assert client.post(run_path + "/cancel", headers=owner).status_code == 200
        assert client.get(run_path + "/events", headers=owner).status_code == 200
        assert client.post(outsider, headers=other, json=payload).status_code == 202
        assert retry_started.wait(3) and len(runtime.resumed) == 2
