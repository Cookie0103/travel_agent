"""真实PG异步记忆抽取：run结束后提议、来源核验、卡片追加与失败隔离。"""

import asyncio
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.domain.execution import RunContext, RuntimeOutcome
from backend.domain.preferences import PreferenceVersion
from backend.limits import ProbeError
from backend.persistence.models import ChoiceCardRow, MemoryFactRow
from backend.services.common import transaction
from backend.services.memory import MemoryService
from backend.services.memory_extractor import MemoryExtractor
from backend.services.preferences import PreferenceService
from backend.services.runs import MessageInput, RunService, RunView
from backend.services.travel import TravelService
from tests.integration.memory.test_memory import click
from tests.support.fakes import FakeRuntime

pytestmark = pytest.mark.integration


class ScriptedCall:
    """按顺序返回预设模型输出，并记录收到的输入；不模拟模型质量。"""

    def __init__(self, *outputs: object) -> None:
        self.outputs, self.payloads = list(outputs), list[dict[str, object]]()

    async def __call__(self, payload: dict[str, object]) -> str:
        self.payloads.append(payload)
        output = self.outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        return json.dumps(output, ensure_ascii=False)


def service_for(
    travel: TravelService, call: ScriptedCall, answer: str = "好的"
) -> tuple[RunService, FakeRuntime]:
    runtime = FakeRuntime(RuntimeOutcome(text=answer, sdk_session_id="synthetic"))
    service = RunService(
        travel.database,
        live_enabled=True,
        runtime_factory=lambda _: runtime,
        memory_extractor=MemoryExtractor(travel.database, call),
    )
    return service, runtime


async def turn(
    service: RunService, context: RunContext, text: str, mode: str = "deepseek"
) -> RunView:
    run = await service.submit(
        context.user_id,
        context.session_id,
        MessageInput.model_validate(
            {"client_message_id": str(uuid4()), "text": text, "mode": mode}
        ),
    )
    await asyncio.gather(*tuple(service.tasks.values()))
    return run


def op(quote: str, value: str = "慢节奏", **extra: object) -> dict[str, object]:
    return {"op": "ADD", "key": "pace", "value": value, "quote": quote, **extra}


def test_extraction_runs_after_completion_and_appends_confirm_card(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    call = ScriptedCall({"ops": [op("以后都按慢节奏来")]})
    service, _ = service_for(travel, call, answer="明白，会请你在卡片里确认")

    async def exercise() -> None:
        try:
            run = await turn(service, context, "我以后都按慢节奏来，请记住")
            pending = await service.get(context.user_id, run.run_id)
            assert pending.status == "completed"  # 终态不等抽取
            result = await service.memory_settled(run.run_id)
            assert result is not None and result.proposed == 1 and len(result.cards) == 1
            # 抽取器只收到用户原话、助手最终文本和已确认事实，没有工具结果。
            assert set(call.payloads[0]) == {"turns", "active_memory"}
            assert call.payloads[0]["turns"] == [
                {"user": "我以后都按慢节奏来，请记住", "assistant": "明白，会请你在卡片里确认"}
            ]
            done = await service.get(context.user_id, run.run_id)
            assert done.memory_pending is None
            cards = [
                p["presentation"]["data"]  # type: ignore[index]
                for p in done.presentations
                if p.get("tool_name") == "memory_extractor"
            ]
            assert [c["kind"] for c in cards] == ["memory_confirm"]
            async with transaction(travel.database) as db:
                card = await db.get(ChoiceCardRow, cards[0]["choice_id"])
                assert card is not None and card.source_run_id == run.run_id
            await click(travel, context, result.cards[0], "remember")
            facts = await MemoryService(travel.database).facts(context.user_id)
            assert [(f.key, f.value, f.status, f.source_run_id) for f in facts] == [
                ("pace", "慢节奏", "active", run.run_id)
            ]
        finally:
            await service.close()

    runner.run(exercise())


def test_quote_sources_are_recent_user_turns_only_and_duplicates_stay_silent(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    call = ScriptedCall(
        {"ops": []},
        {
            "ops": [
                op("平时都喜欢慢节奏"),  # 上一轮原话：在最近几轮内，可作来源
                op("我推荐你慢节奏", key="evening_end", value="21点"),  # 助手文字不是来源
                {"op": "ADD", "key": "pace", "value": "任意节奏", "quote": "按刚才说的"},
            ]
        },
        {"ops": [op("平时都喜欢慢节奏")]},  # 重读同一句：不重复出卡
    )
    service, runtime = service_for(travel, call)

    async def exercise() -> None:
        try:
            await turn(service, context, "我平时都喜欢慢节奏的旅行")
            runtime.outcome = RuntimeOutcome(text="我推荐你慢节奏", sdk_session_id="synthetic")
            second = await turn(service, context, "以后就按刚才说的记下来")
            result = await service.memory_settled(second.run_id)
            assert result is not None and (result.proposed, result.invalid) == (1, 2)
            third = await turn(service, context, "继续")
            again = await service.memory_settled(third.run_id)
            assert again is not None and again.proposed == 1 and again.cards == ()
            async with transaction(travel.database) as db:
                rows = list(
                    await db.scalars(
                        select(MemoryFactRow).where(MemoryFactRow.user_id == context.user_id)
                    )
                )
            assert [(row.key, row.status) for row in rows] == [("pace", "proposed")]
        finally:
            await service.close()

    runner.run(exercise())


def test_failures_offline_mode_and_forgetting_never_touch_run_outcome(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    call = ScriptedCall(ProbeError("unavailable", "模型不可用"), {"ops": [op("以后都慢节奏")]})
    service, _ = service_for(travel, call)

    async def exercise() -> None:
        try:
            failed = await turn(service, context, "以后都慢节奏")
            result = await service.memory_settled(failed.run_id)
            assert result is not None and result.skipped == "model_unavailable"
            assert (await service.get(context.user_id, failed.run_id)).status == "completed"
            offline = await turn(service, context, "以后都慢节奏", mode="offline")
            assert await service.memory_settled(offline.run_id) is None
            assert len(call.payloads) == 1
            # 用户“忘记全部偏好”后，遗忘前完成的轮次不能再被抽取成提议。
            preferences = PreferenceService(travel.database)
            current = await preferences.get(context.user_id)
            await preferences.change(
                context.user_id, PreferenceVersion(expected_revision=current.revision)
            )
            late = await MemoryExtractor(travel.database, call).extract(
                RunContext(context.user_id, context.session_id, failed.run_id)
            )
            assert late.skipped == "no_source" and len(call.payloads) == 1
            async with transaction(travel.database) as db:
                assert not list(
                    await db.scalars(
                        select(MemoryFactRow).where(MemoryFactRow.user_id == context.user_id)
                    )
                )
        finally:
            await service.close()

    runner.run(exercise())


def test_next_live_turn_completes_while_previous_extraction_is_pending(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    release = asyncio.Event()

    class SlowCall(ScriptedCall):
        async def __call__(self, payload: dict[str, object]) -> str:
            await release.wait()
            return await super().__call__(payload)

    service, runtime = service_for(travel, SlowCall({"ops": []}, {"ops": []}))

    async def exercise() -> None:
        try:
            first = await turn(service, context, "第一轮")
            assert (await service.get(context.user_id, first.run_id)).memory_pending is True
            second = await service.submit(
                context.user_id,
                context.session_id,
                MessageInput.model_validate(
                    {"client_message_id": str(uuid4()), "text": "第二轮", "mode": "deepseek"}
                ),
            )
            await asyncio.wait_for(asyncio.gather(*tuple(service.tasks.values())), timeout=5)
            assert not release.is_set()
            assert (await service.get(context.user_id, first.run_id)).memory_pending is True
            assert len(runtime.resumed) == 2
            assert (await service.get(context.user_id, second.run_id)).status == "completed"
        finally:
            release.set()
            await service.close()

    runner.run(exercise())


def test_memory_confirm_card_finishing_during_read_is_never_silently_lost(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.persistence import runs

    runner, travel, context = travel_setup
    release = asyncio.Event()

    class Held(ScriptedCall):
        async def __call__(self, payload: dict[str, object]) -> str:
            await release.wait()
            return await super().__call__(payload)

    service, _ = service_for(travel, Held({"ops": [op("以后都按慢节奏来")]}))
    original = runs.presentations

    async def exercise() -> None:
        try:
            run = await turn(service, context, "我以后都按慢节奏来，请记住")

            async def during(db: AsyncSession, run_id: UUID) -> tuple[dict[str, object], ...]:
                prior = await original(db, run_id)
                release.set()
                await asyncio.wait_for(service.memory_settled(run_id), 5)
                return prior

            monkeypatch.setattr(runs, "presentations", during)
            result = await service.get(context.user_id, run.run_id)
            assert result.memory_pending or result.presentations
            current = await service.get(context.user_id, run.run_id)
            assert current.memory_pending is None and current.presentations
            assert not service.extraction_locks
        finally:
            release.set()
            await service.close()

    runner.run(exercise())


@pytest.mark.parametrize(
    ("sources", "quote", "value", "permitted"),
    [
        (["同事一直喜欢泡温泉，我没有这爱好，别当作我的偏好。"], "一直喜欢泡温泉", "温泉", False),
        (
            ["朋友一直喜欢逛博物馆，我没有这爱好，别当作我的偏好。"],
            "我没有这爱好",
            "不喜欢博物馆",
            False,
        ),
        (["同行的爸爸喜欢拍照。"], "喜欢拍照", "摄影", False),
        (["我一直喜欢吃甜点。", "这个不要记下来。"], "一直喜欢吃甜点", "甜点", False),
        (["他说“我一直喜欢拍照”。"], "我一直喜欢拍照", "摄影", False),
        (["同事喜欢温泉，我平时喜欢寺院。"], "平时喜欢寺院", "寺院", True),
        (["我一般不喜欢人多的地方。"], "不喜欢人多的地方", "不喜欢拥挤", True),
        (["我和家人一直喜欢爬山。"], "一直喜欢爬山", "爬山", True),
        (["我一直喜欢和朋友一起摄影。"], "一直喜欢和朋友一起摄影", "摄影", True),
        (["我平时喜欢看展。", "按刚才的记住。"], "平时喜欢看展", "看展", True),
    ],
)
def test_extracted_long_term_interest_needs_personal_evidence(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    sources: list[str],
    quote: str,
    value: str,
    permitted: bool,
) -> None:
    runner, travel, context = travel_setup
    outputs: list[dict[str, object]] = [{"ops": []} for _ in sources[:-1]]
    service, _ = service_for(
        travel, ScriptedCall(*outputs, {"ops": [op(quote, key="interest", value=value)]})
    )

    async def check() -> None:
        try:
            result = None
            for text in sources:
                run = await turn(service, context, text)
                result = await service.memory_settled(run.run_id)
            assert result is not None
            assert (result.proposed, result.invalid, len(result.cards)) == (
                int(permitted),
                int(not permitted),
                int(permitted),
            )
            facts = await MemoryService(travel.database).facts(context.user_id)
            assert [f.status for f in facts] == (["proposed"] if permitted else [])
        finally:
            await service.close()

    runner.run(check())


def test_delayed_extraction_observes_later_refusal(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup
    release = asyncio.Event()
    started = asyncio.Event()

    class SlowCall(ScriptedCall):
        async def __call__(self, payload: dict[str, object]) -> str:
            started.set()
            await release.wait()
            return await super().__call__(payload)

    service, _ = service_for(travel, SlowCall({"ops": [op("平时都喜欢慢节奏")]}, {"ops": []}))

    async def check() -> None:
        try:
            first = await turn(service, context, "我平时都喜欢慢节奏。")
            await asyncio.wait_for(started.wait(), 5)
            await turn(service, context, "我不希望你记录这个偏好。")
            release.set()
            result = await service.memory_settled(first.run_id)
            assert result and result.invalid == 1 and not result.cards
            assert not await MemoryService(travel.database).facts(context.user_id)
        finally:
            release.set()
            await service.close()

    runner.run(check())
