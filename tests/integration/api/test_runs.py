"""R01/R03：真实PostgreSQL消息去重、单会话执行、取消、SSE归属与持久读取。"""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from psycopg.errors import DeadlockDetected
from sqlalchemy import URL
from sqlalchemy.exc import OperationalError

from backend.adapters.decision_model import DecisionClient
from backend.agent.runtime import EventSink
from backend.api.app import create_app
from backend.domain.execution import RunContext, RuntimeOutcome
from backend.persistence import runs
from backend.services.common import ServiceError
from backend.services.intent import SCOPE_REPLY
from backend.services.runs import MessageInput, RunService
from backend.services.sessions import SessionService
from backend.services.travel import TravelService
from tests.integration.api.test_sessions import login
from tests.integration.travel.test_travel import evidence
from tests.integration.travel.test_travel import travel_setup as travel_setup
from tests.support.fakes import FakeRuntime
from tests.support.runner import SELECTOR_OPTIONS

pytestmark = pytest.mark.integration


def test_optional_local_intent_intercepts_only_consistent_off_topic_decisions(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    runtime = FakeRuntime(RuntimeOutcome(text="继续旅行", sdk_session_id="test"))
    observed: list[str] = []

    def decide(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = json.loads(payload["state"])["用户原话"]
        observed.append(text)
        if text == "服务离线":
            return httpx.Response(503)
        first = next(iter(payload["questions"]["off_topic"]["criteria"]))
        p = 0.98 if text == "写排序代码" or (text == "不确定" and first == "yes") else 0.1
        return httpx.Response(
            200,
            json={
                "model": "test",
                "answers": {
                    "off_topic": {"type": "choice", "probabilities": {"yes": p, "no": 1 - p}}
                },
            },
        )

    model = DecisionClient(
        "http://127.0.0.1:8126", "test", "local", None, transport=httpx.MockTransport(decide)
    )
    service = RunService(travel.database, intent_client=model, runtime_factory=lambda _: runtime)

    async def exercise() -> None:
        for text in ("写排序代码", "不确定", "服务离线", "第二个"):
            run = await service.submit(
                context.user_id,
                context.session_id,
                MessageInput(client_message_id=uuid4(), text=text),
            )
            await asyncio.gather(*tuple(service.tasks.values()))
            final = await service.get(context.user_id, run.run_id)
            assert final.status == "completed"
            assert final.answer == (SCOPE_REPLY if text == "写排序代码" else "继续旅行")
        assert len(runtime.resumed) == 3
        assert observed.count("写排序代码") == 2 and observed.count("服务离线") == 1
        await service.close()

    runner.run(exercise())


@pytest.mark.parametrize(
    "reason", ["request_limit", "request_too_large", "budget_limit", "local_guard"]
)
def test_local_stop_reason_survives_real_pg_event_restore(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    reason: str,
) -> None:
    runner, travel, context = travel_setup
    service = RunService(
        travel.database,
        runtime_factory=lambda _: FakeRuntime(RuntimeOutcome(code="blocked", reason=reason)),
    )

    async def exercise() -> None:
        run = await service.submit(
            context.user_id,
            context.session_id,
            MessageInput(client_message_id=uuid4(), text="合成保护停止"),
        )
        await asyncio.gather(*tuple(service.tasks.values()))
        restored = RunService(travel.database)
        events = await restored.events(context.user_id, run.run_id, 0)
        assert events[-1]["kind"] == "failed"
        assert events[-1]["code"] == "blocked" and events[-1]["reason"] == reason
        assert (await restored.get(context.user_id, run.run_id)).status == "failed"
        await restored.close()
        await service.close()

    runner.run(exercise())


def test_persistence_failure_exposes_only_type_sqlstate_and_requires_recovery(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R12/R17：真实PG终态写入故障，不假报完成；诊断不输出原始SQL/参数。"""
    runner, travel, context = travel_setup
    service = RunService(
        travel.database,
        runtime_factory=lambda executor: FakeRuntime(
            RuntimeOutcome(text="完成", sdk_session_id="synthetic")
        ),
    )

    async def fail(*args: object) -> None:
        raise OperationalError(
            "private SQL", {"key": "secret-value"}, DeadlockDetected("private original message")
        )

    monkeypatch.setattr(runs, "finish", fail)
    monkeypatch.setattr(runs, "recover", fail)  # 数据库仍不可用：在线恢复也失败

    async def exercise() -> None:
        run = await service.submit(
            context.user_id,
            context.session_id,
            MessageInput(client_message_id=uuid4(), text="查询"),
        )
        await asyncio.gather(*tuple(service.tasks.values()))
        with pytest.raises(ServiceError, match="需要恢复核对"):
            await service.get(context.user_id, run.run_id)
        assert run.run_id in service.persistence_failures
        await service.close()

    runner.run(exercise())
    assert "error=ServiceError sqlstate=40P01" in caplog.text
    assert "private" not in caplog.text and "secret-value" not in caplog.text


class WaitingRuntime(FakeRuntime):
    async def execute(
        self,
        context: RunContext,
        prompt: str,
        sdk_session_id: str | None,
        emit: EventSink,
        cancelled: asyncio.Event,
    ) -> RuntimeOutcome:
        self.resumed.append(sdk_session_id)
        await cancelled.wait()
        # 故意模拟模型在取消时仍返回成功，数据库裁决必须保持取消。
        return self.outcome


def test_concurrent_duplicate_message_runs_once_and_other_message_conflicts(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    runtime = WaitingRuntime(RuntimeOutcome(text="late", sdk_session_id="fake-session"))
    service = RunService(travel.database, runtime_factory=lambda executor: runtime)
    message = MessageInput(client_message_id=uuid4(), text="京都博物馆")

    async def exercise() -> None:
        first, duplicate = await asyncio.gather(
            *(service.submit(context.user_id, context.session_id, message) for _ in range(2))
        )
        assert first.run_id == duplicate.run_id
        with pytest.raises(ServiceError, match="已有执行"):
            await service.submit(
                context.user_id,
                context.session_id,
                message.model_copy(update={"client_message_id": uuid4()}),
            )
        with pytest.raises(ServiceError, match="不同内容"):
            await service.submit(
                context.user_id, context.session_id, message.model_copy(update={"text": "changed"})
            )
        await service.cancel(context.user_id, first.run_id)
        await service.close()
        assert runtime.resumed == [None]
        final = await service.get(context.user_id, first.run_id)
        assert final.status == "cancelled" and final.error_code == "cancelled"
        events = await service.events(context.user_id, first.run_id, 0)
        assert [event["kind"] for event in events] == ["started", "cancelled"]
        assert [event["sequence"] for event in events] == [1, 2]
        assert await service.cancel(context.user_id, first.run_id) == final
        assert (
            await service.submit(context.user_id, context.session_id, message)
        ).run_id == first.run_id

    runner.run(exercise())


def test_failed_runtime_persists_one_terminal_and_releases_session(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    service = RunService(
        travel.database,
        runtime_factory=lambda executor: FakeRuntime(
            RuntimeOutcome(code="unavailable", reason="fixture")
        ),
    )

    async def exercise() -> None:
        for _ in range(2):
            run = await service.submit(
                context.user_id,
                context.session_id,
                MessageInput(client_message_id=uuid4(), text="查询"),
            )
            await asyncio.gather(*tuple(service.tasks.values()))
            assert (await service.get(context.user_id, run.run_id)).status == "failed"
            events = await service.events(context.user_id, run.run_id, 0)
            assert [event["kind"] for event in events] == ["started", "failed"]

    runner.run(exercise())


def test_run_deadline_is_timeout_not_user_cancel(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, context = travel_setup
    monkeypatch.setattr("backend.services.runs.RUN_TIMEOUT", 0.01)
    runtime = WaitingRuntime(RuntimeOutcome(sdk_session_id="fake"))
    service = RunService(travel.database, runtime_factory=lambda executor: runtime)

    async def exercise() -> None:
        run = await service.submit(
            context.user_id,
            context.session_id,
            MessageInput(client_message_id=uuid4(), text="挂起"),
        )
        await asyncio.gather(*tuple(service.tasks.values()))
        final = await service.get(context.user_id, run.run_id)
        events = await service.events(context.user_id, run.run_id, 0)
        assert final.status == "failed" and final.error_code == "timeout"
        assert events[-1]["kind"] == "failed" and events[-1]["code"] == "timeout"

    runner.run(exercise())


def test_api_run_events_are_private_and_new_app_does_not_reexecute(postgres_url: URL) -> None:
    sessions = SessionService(postgres_url, demo_enabled=True)
    runtime = FakeRuntime(RuntimeOutcome(text="离线结果", sdk_session_id="fake"), ("离线结果",))
    service = RunService(sessions.database, runtime_factory=lambda executor: runtime)
    app = create_app(sessions, runs_service=service)
    with TestClient(app, backend_options=SELECTOR_OPTIONS) as client:
        available = client.get("/models")
        assert available.status_code == 200
        assert [item["id"] for item in available.json()] == ["offline", "deepseek", "claude"]
        owner, other = login(client), login(client)
        session_id = client.post("/sessions", headers=owner).json()["session_id"]
        path = f"/sessions/{session_id}/messages"
        message = {"client_message_id": str(uuid4()), "text": "京都"}
        assert client.post(path, headers=other, json=message).status_code == 404
        for mode in ("deepseek", "claude"):
            assert (
                client.post(path, headers=owner, json={**message, "mode": mode}).status_code == 403
            )
        created = client.post(path, headers=owner, json=message)
        assert created.status_code == 202
        run_path = "/runs/" + created.json()["run_id"]
        event_path = run_path + "/events"
        stream = client.get(event_path, headers=owner)
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert "no-transform" in stream.headers["cache-control"]
        assert stream.headers["x-accel-buffering"] == "no"
        events = [
            json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")
        ]
        assert [event["kind"] for event in events] == ["started", "text", "completed"]
        assert client.get(run_path, headers=owner).json()["answer"] == "离线结果"
        assert client.get(run_path, headers=other).status_code == 404
        assert client.get(event_path, headers=other).status_code == 404
        assert client.post(run_path + "/cancel", headers=other).status_code == 404
        assert (
            client.get(event_path, headers={**owner, "Last-Event-ID": "invalid"}).status_code == 422
        )
        assert client.get(event_path + "?after=999", headers=owner).status_code == 422
        assert (
            client.post(path, headers=owner, json=message).json()["run_id"]
            == created.json()["run_id"]
        )
    with TestClient(
        create_app(SessionService(postgres_url)), backend_options=SELECTOR_OPTIONS
    ) as restarted:
        replay = restarted.get(event_path, headers={**owner, "Last-Event-ID": "2"})
        assert "id: 3" in replay.text and "id: 1" not in replay.text
        assert restarted.get(run_path, headers=owner).json()["status"] == "completed"
    assert runtime.resumed == [None]


def test_next_turn_gets_bounded_owned_dialogue_and_valid_evidence(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    from datetime import UTC, datetime, timedelta

    runner, travel, context = travel_setup
    runtime = FakeRuntime(RuntimeOutcome(text="刚才第二个景点是二条城", sdk_session_id="fake"))
    service = RunService(travel.database, runtime_factory=lambda executor: runtime)

    async def exercise() -> None:
        request = await travel.read_request(context)
        valid = evidence(request, "place")
        expired = evidence(request, "place").model_copy(
            update={
                "retrieved_at": datetime.now(UTC) - timedelta(hours=1),
                "valid_until": datetime.now(UTC) - timedelta(minutes=1),
            }
        )
        await travel.record_evidence(context, [valid])
        from backend.persistence.travel import add_evidence
        from backend.services.common import transaction

        async with transaction(travel.database) as db:
            await add_evidence(db, context, [expired])
        for index in range(3):
            await service.submit(
                context.user_id,
                context.session_id,
                MessageInput(client_message_id=uuid4(), text=f"提问{index}"),
            )
            await asyncio.gather(*tuple(service.tasks.values()))
        recalled = await travel.business_context(context)
        observed_at = datetime.fromisoformat(str(recalled["observed_at"]))
        assert valid.valid_until is not None
        assert valid.retrieved_at <= observed_at < valid.valid_until
        assert recalled["recent_dialogue"] == [
            {"user": f"提问{i}", "assistant": runtime.outcome.text, "truncated": False}
            for i in (1, 2)
        ]
        refs = recalled["evidence_references"]
        assert (
            isinstance(refs, list)
            and len(refs) == 1
            and refs[0]["evidence_id"] == str(valid.evidence_id)
        )
        with pytest.raises(ServiceError, match="会话不存在"):
            await travel.business_context(RunContext(uuid4(), context.session_id))

    runner.run(exercise())


@pytest.mark.parametrize(
    "reason,expected",
    [
        ("upstream_http_402", "DeepSeek 返回 402：账户余额不足，请充值后重试"),
        ("live_failed", "执行未完成：provider_error"),
    ],
)
def test_live_upstream_http_error_is_shown_in_run_answer(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    expected: str,
) -> None:
    """供应商HTTP错误的状态码说明进入本轮answer；其他失败保持原通用文案。"""
    runner, travel, context = travel_setup
    service = RunService(travel.database, live_enabled=True)
    monkeypatch.setattr(
        RunService,
        "_runtime",
        lambda self, mode, executor: FakeRuntime(
            RuntimeOutcome(code="provider_error", reason=reason)
        ),
    )

    async def exercise() -> None:
        run = await service.submit(
            context.user_id,
            context.session_id,
            MessageInput(client_message_id=uuid4(), text="查询", mode="deepseek"),
        )
        await asyncio.gather(*tuple(service.tasks.values()))
        final = await service.get(context.user_id, run.run_id)
        assert final.error_code == "provider_error" and final.answer == expected
        assert "secret" not in final.answer
        await service.close()

    runner.run(exercise())


def test_saved_live_answer_and_legacy_notice_do_not_depend_on_memory(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """D1：PG 是最终回答的事实来源；旧占位无法补造，重启不改内容。"""
    from datetime import UTC, datetime

    from backend.services.common import transaction
    from backend.services.history import HistoryService

    runner, travel, context = travel_setup
    service = RunService(travel.database)
    notice = "实时回复仅供本轮查看；行程引用已保存，详情按需更新。"

    async def exercise() -> None:
        for answer in ("合成实时全文", notice):
            async with transaction(travel.database) as db:
                row = await runs.create(
                    db, context.user_id, context.session_id, uuid4(), "合成实时问题", "deepseek"
                )
                row.status = "completed"
                row.answer = answer
                row.last_sequence = 3
                row.finished_at = datetime.now(UTC)
                run_id = row.id
            current = await service.get(context.user_id, run_id)
            page = await HistoryService(travel.database).runs(
                context.user_id, context.session_id, 20, None
            )
            restored = next(item for item in page.items if item.run_id == run_id)
            restarted = await RunService(travel.database).get(context.user_id, run_id)
            assert current.answer == restored.answer == restarted.answer == answer
            assert current.last_sequence == restarted.last_sequence == 3
        assert not service.tasks

    runner.run(exercise())
