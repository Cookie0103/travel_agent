"""真实 PG 检查原话、版本与单边界更新。"""

import asyncio
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext, RuntimeOutcome
from backend.domain.travel_request import RequestPatch
from backend.persistence import runs
from backend.services.common import transaction
from backend.services.travel import TravelService
from backend.tools.stay_window import resolve

pytestmark = pytest.mark.integration
COMMAND = "请把换城日期改成6月1日。"
ARGS: dict[str, object] = dict(
    expected_revision=2, mode="apply", boundary="transfer", day="2027-06-01"
)


async def start(service: TravelService, ctx: RunContext, user_text: str) -> RunContext:
    async with transaction(service.database) as db:
        run = await runs.create(
            db, ctx.user_id, ctx.session_id, uuid4(), COMMAND, "offline", user_text=user_text
        )
        return RunContext(ctx.user_id, ctx.session_id, run.id)


async def setup_trip(service: TravelService, ctx: RunContext) -> None:
    await service.patch_request(
        ctx,
        RequestPatch.model_validate(
            dict(
                expected_revision=1,
                set=dict(
                    segments=[
                        dict(
                            city="京都",
                            arrive="2027-05-27",
                            depart="2027-05-31",
                            hotel_search_location="京都站",
                        ),
                        dict(
                            city="神户",
                            arrive="2027-05-31",
                            depart="2027-06-06",
                            hotel_search_location="三宫",
                        ),
                    ],
                    lodging_budget=dict(
                        amount=dict(upper=19000), basis="per_room_night", currency="JPY"
                    ),
                ),
            )
        ),
    )


def test_real_user_text_overrides_prompt_and_manual_conditions_survive(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, service, ctx = travel_setup

    async def exercise() -> None:
        await setup_trip(service, ctx)
        original = await service.get_request_view(ctx)
        tentative = await start(service, ctx, "假如换城改到6月1日，住几晚？别改表。")
        assert (await resolve(service, tentative, ARGS)).code == "blocked"
        quote = await resolve(service, tentative, ARGS | {"mode": "quote"})
        assert quote.data["status"] == "quoted" and quote.data["request_revision"] == 2
        assert quote.data["total_nights"] == 10
        assert await service.get_request_view(ctx) == original
        async with transaction(service.database) as db:
            await runs.finish(db, tentative, RuntimeOutcome(text="已试算"))
        confirmed = await start(service, ctx, COMMAND)
        result = await resolve(service, confirmed, ARGS)
        assert result.data["status"] == "applied" and result.data["request_revision"] == 3
        assert result.data["segments"] == quote.data["segments"]
        after = await service.get_request_view(ctx)
        expected = original.model_dump(mode="json")
        expected["segments"][0]["depart"] = expected["segments"][1]["arrive"] = "2027-06-01"
        expected["revision"] = 3
        expected["field_sources"]["segments"] = "conversation"
        assert after.model_dump(mode="json") == expected
        assert (await resolve(service, confirmed, ARGS)).code == "conflict"
        assert await service.get_request_view(ctx) == after

    runner.run(exercise())


def test_intervening_manual_edit_is_not_overwritten(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, service, ctx = travel_setup

    async def exercise() -> None:
        await setup_trip(service, ctx)
        current = await start(service, ctx, COMMAND)
        before = await service.read_request(ctx)
        trusted = service.trusted_user_text

        async def concurrent_edit(context: RunContext) -> str:
            await service.patch_request(
                context, RequestPatch.model_validate({"expected_revision": 2, "set": {"adults": 3}})
            )
            return await trusted(context)

        monkeypatch.setattr(service, "trusted_user_text", concurrent_edit)
        result = await resolve(service, current, ARGS)
        assert result.code == "conflict"
        assert await service.read_request(ctx) == before.model_copy(
            update={"revision": 3, "adults": 3}
        )

    runner.run(exercise())


@pytest.mark.parametrize("scoped", [False, True])
def test_preview_needs_separate_click_and_matching_intent(
    scoped: bool,
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    from backend.domain.execution import RuntimeEvent, event_metadata
    from eval.evolve.stay_confirmation import confirm

    runner, service, ctx = travel_setup

    async def exercise() -> None:
        await setup_trip(service, ctx)
        text = "只改计划，换城改到6月1日，别动订单。" if scoped else COMMAND
        current = await start(service, ctx, text)
        before = await service.read_request(ctx)
        if scoped:
            assert (await resolve(service, current, ARGS, scoped_preview=True)).code == "blocked"
            assert (await resolve(service, current, {**ARGS, "mode": "prepare"})).code == "blocked"
        result = await resolve(service, current, {**ARGS, "mode": "prepare"}, scoped_preview=scoped)
        assert result.data["status"] == "needs_confirmation"
        assert await service.read_request(ctx) == before
        key = uuid4()
        events = [
            event_metadata(
                RuntimeEvent(
                    current,
                    kind,
                    tool_call_id=key,
                    tool_name="resolve_stay_dates",
                    result_empty=False,
                    request_revision=2,
                    presentation=result.payload() if kind == "presentation" else None,
                )
            )
            for kind in ("tool_started", "tool_finished", "presentation")
        ]
        assert events[-1].presentation and "message" not in str(events[-1].presentation)
        initial = {"request": before.model_dump(mode="json", exclude_none=True)}
        final = {**initial, "status": "completed"}
        intent = {"mode": "apply", "new": ["2027-05-27", "2027-06-01", "2027-06-06"]}
        assert await confirm(service, current, initial, final, intent, []) == "none"
        assert await confirm(service, current, initial, final, intent, events[-1:]) == "invalid"
        for invalid in ({**intent, "mode": "quote"}, {**intent, "new": []}):
            assert await confirm(service, current, initial, final, invalid, events) == "declined"
            assert await service.read_request(ctx) == before
        async with transaction(service.database) as db:
            await runs.finish(db, current, RuntimeOutcome(text="请核对日期", sdk_session_id=None))
        assert await confirm(service, current, initial, final, intent, events) == "confirmed"
        saved = await service.read_request(ctx)
        assert saved.revision == before.revision + 1 and saved.segments
        assert str(saved.segments[0].depart) == str(saved.segments[1].arrive) == "2027-06-01"
        assert saved.segments[1].hotel_search_location == "三宫"

    runner.run(exercise())


def test_refusal_shortcut_is_read_only_with_exactly_original_parameters(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, service, ctx = travel_setup

    async def exercise() -> None:
        await setup_trip(service, ctx)
        initial = await service.get_request_view(ctx)
        no_date = await start(service, ctx, "我打算稍后决定是否换城。")
        assert (await resolve(service, no_date, ARGS, preview_on_refusal=True)).code == "blocked"
        async with transaction(service.database) as db:
            await runs.finish(db, no_date, RuntimeOutcome(text="请确认日期"))
        current = await start(service, ctx, "航班时间变了，请把换城日改到6月1日。")
        denied = await resolve(service, current, ARGS)
        assert denied.detail == ("unverified_change",)
        preview = await resolve(service, current, ARGS, preview_on_refusal=True)
        manual = await resolve(service, current, ARGS | {"mode": "prepare"})
        assert preview.data == manual.data and preview.data["status"] == "needs_confirmation"
        for overrides, code in (
            ({"expected_revision": 1}, "conflict"),
            ({"mode": "quote", "boundary": "departure"}, "blocked"),
            ({"day": "2027-06-42"}, "validation"),
            ({"day": "2028-10-01"}, "blocked"),
        ):
            result = await resolve(service, current, ARGS | overrides, preview_on_refusal=True)
            assert result.code == code and "component" not in result.data
        assert await service.get_request_view(ctx) == initial

    runner.run(exercise())
