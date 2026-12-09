"""房型偏好必须明确；查询前澄清，不损坏旧报价读取。"""

import asyncio

import httpx
import pytest

from backend.adapters.google_maps import GoogleMaps
from backend.adapters.live_data import LiveData
from backend.adapters.rakuten import Rakuten
from backend.agent.demo import demo_command
from backend.agent.fixture_runtime import FixtureRuntime
from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.hotels import HotelOffer, HotelRate
from backend.domain.travel_request import RequestPatch
from backend.providers.hotel_fixture import load_rates
from backend.services.common import ServiceError
from backend.services.hotels import HotelService
from backend.services.travel import TravelService
from backend.services.views import HotelPresentation
from backend.tools.travel import TravelToolExecutor
from tests.integration.travel.test_travel import travel_setup as travel_setup
from tests.integration.user_turn import start_turn
from tests.unit.adapters.test_external_data import _CountingUsage

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("prompt", ["房型无要求，双床，推荐酒店", "独立房间，接受宿舍，推荐酒店"])
def test_conflicting_room_expressions_clarify_without_any_search_or_revision_change(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    prompt: str,
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        before = await travel.get_request_view(context)
        events: list[RuntimeEvent] = []
        result = await FixtureRuntime(TravelToolExecutor(travel)).execute(
            context, prompt, None, events.append, asyncio.Event()
        )
        assert result.code is None and "确定" in result.text
        assert [event.kind for event in events] == ["text"]
        assert await travel.get_request_view(context) == before

    runner.run(exercise())


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("住宿改为接受宿舍，床型大床", ["不坐飞机", "房型：禁烟", "床型：双床", "住宿：接受宿舍"]),
        ("床型改为大床，住宿接受宿舍", ["不坐飞机", "住宿：独立房间", "房型：禁烟", "床型：大床"]),
    ],
)
def test_explicit_room_group_cannot_authorize_ordinary_mention_of_other_manual_group(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    prompt: str,
    expected: list[str],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "hard_constraints": [
                            "不坐飞机",
                            "住宿：独立房间",
                            "房型：禁烟",
                            "床型：双床",
                        ]
                    },
                }
            ),
        )
        assert (await travel.get_request_view(context)).field_sources[
            "hard_constraints"
        ] == "user_form"
        events: list[RuntimeEvent] = []
        # 来源核对读执行记录里的用户原话；没有执行记录时所有声明都按未声明处理。
        turn = await start_turn(travel, context, prompt)
        result = await FixtureRuntime(TravelToolExecutor(travel)).execute(
            turn, prompt, None, events.append, asyncio.Event()
        )
        assert result.code is None
        assert (await travel.read_request(turn)).hard_constraints == tuple(expected)
        assert "手动房型" in result.text

    runner.run(exercise())


def test_missing_room_preferences_do_not_block_query_but_conflict_does(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, travel, context = travel_setup
    calls: list[bool] = []

    def counted() -> tuple[tuple[HotelRate, ...], str]:
        calls.append(True)
        return load_rates()

    monkeypatch.setattr("backend.services.hotels.load_rates", counted)

    async def exercise() -> None:
        update = await travel.patch_request(
            context,
            RequestPatch.model_validate({"expected_revision": 1, "clear": ["hard_constraints"]}),
        )
        # 2026-10-19 少问流程：三组房型偏好都没说也直接查询（按无要求）。
        records = await HotelService(travel).search(context, update.request.revision, limit=1)
        assert len(records) == 2 and calls == [True]
        assert (
            await HotelService(travel).present(
                context, update.request.revision, tuple(record.evidence_id for record in records)
            )
        )["cards"]
        update = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": update.request.revision,
                    "set": {"hard_constraints": ["床型：大床", "床型：双床"]},
                }
            ),
        )
        with pytest.raises(ServiceError) as blocked:
            await HotelService(travel).search(context, update.request.revision, limit=1)
        assert blocked.value.reason == "hotel_room_preferences_missing"
        assert "床型" in str(blocked.value) and calls == [True]

    runner.run(exercise())


def test_conflicting_preferences_block_live_search_and_refresh_but_old_quotes_read(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        service = HotelService(travel)
        original = (await service.search(context, 1, limit=1))[0]
        update = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {"expected_revision": 1, "set": {"hard_constraints": ["床型：大床", "床型：双床"]}}
            ),
        )
        restored = await service.present(context, update.request.revision, (original.evidence_id,))
        panel = HotelPresentation.model_validate(restored)
        assert not panel.cards and panel.comparison.room_preferences_question
        # 新硬条件互相冲突，不能主动推荐；用户仍可打开之前的报价进行比较。
        again = await start_turn(travel, context, "展示所有房型报价")
        explicit = await service.present(again, update.request.revision, (original.evidence_id,))
        assert (
            HotelPresentation.model_validate(explicit).cards[0].evidence_id == original.evidence_id
        )
        usage = _CountingUsage({})

        def never(query: httpx.Request) -> httpx.Response:
            pytest.fail("偏好矛盾不能调用Google或乐天")

        async with httpx.AsyncClient(transport=httpx.MockTransport(never)) as http:
            travel.live = LiveData(
                GoogleMaps("test", http, usage),
                Rakuten("test", "test", "", "", http, usage),
                usage,
                http,
                {},
            )
            for operation in (
                service.search(context, update.request.revision),
                service.refresh(context, update.request.revision, original.evidence_id),
            ):
                with pytest.raises(ServiceError) as blocked:
                    await operation
                assert blocked.value.reason == "hotel_room_preferences_missing"
            assert usage.calls == 0
            travel.live = None

    runner.run(exercise())


def test_recommendations_require_verified_rooms_but_user_can_inspect_all_quoted_room_types(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, travel, context = travel_setup
    base = load_rates()[0][0]
    names = ("女性専用ドミトリー", "普通双床", "カプセル", "男性限定大床", "standard twin")
    rates = tuple(
        base.model_copy(update={"hotel_id": str(i), "rate_id": str(i), "room_type": name})
        for i, name in enumerate(names)
    )
    monkeypatch.setattr(
        "backend.services.hotels.load_rates", lambda: (rates, "explicit-synthetic-room-names")
    )

    async def exercise() -> None:
        update = await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {"hard_constraints": ["住宿：独立房间", "房型：无要求", "床型：无要求"]},
                }
            ),
        )
        service = HotelService(travel)
        picked = await service.search(context, update.request.revision, limit=2)
        assert [HotelOffer.model_validate(record.value).hotel_id for record in picked] == ["1", "4"]
        all_quotes = await service.search(context, update.request.revision, limit=5)
        assert [HotelOffer.model_validate(record.value).hotel_id for record in all_quotes] == [
            "1",
            "4",
            "0",
            "2",
            "3",
        ]
        args = {
            "component": "hotel_comparison",
            "expected_revision": update.request.revision,
            "offer_ids": [record.entity_id for record in all_quotes],
        }
        tools = TravelToolExecutor(travel)
        default = await tools.execute(context, "present_travel_result", args)
        panel = HotelPresentation.model_validate(default.data)
        # “普通双床”和“standard twin”没有证实独立房间，不能进入推荐。
        assert not panel.cards and not panel.comparison.comparable
        all_rooms = await start_turn(travel, context, "展示所有房型报价")
        result = await TravelToolExecutor(travel).execute(all_rooms, "present_travel_result", args)
        assert result.code is None
        panel = HotelPresentation.model_validate(result.data)
        assert [card.hotel_id for card in panel.cards] == ["1", "4", "0", "2", "3"]
        assert panel.cards[2].qualification_unknown and panel.cards[2].room_preference_mismatch
        assert panel.cards[3].room_preference_mismatch and not panel.cards[3].qualification_unknown
        assert [card.total for card in panel.cards] == [panel.cards[0].total] * 5
        assert "待核实" in panel.comparison.scope

    runner.run(exercise())


def test_offline_demo_asks_before_tools_only_on_conflicting_preferences(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        events: list[RuntimeEvent] = []
        executor = TravelToolExecutor(travel)
        result = await demo_command(
            executor, context, "演示：比较酒店", events.append, asyncio.Event()
        )
        assert result.code is None and any(event.kind == "presentation" for event in events)
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {"expected_revision": 1, "set": {"hard_constraints": ["床型：大床", "床型：双床"]}}
            ),
        )
        events.clear()
        result = await demo_command(
            executor, context, "演示：比较酒店", events.append, asyncio.Event()
        )
        assert result.code is None and "房型" in result.text
        assert [event.kind for event in events] == ["text"]

    runner.run(exercise())


def test_offline_update_reply_shows_no_fence_tags_to_user(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        prompt = "目的地改成大阪"
        events: list[RuntimeEvent] = []
        turn = await start_turn(travel, context, prompt)
        result = await FixtureRuntime(TravelToolExecutor(travel)).execute(
            turn, prompt, None, events.append, asyncio.Event()
        )
        assert result.code is None and "大阪" in result.text
        assert "untrusted_text" not in result.text
        assert all("untrusted_text" not in (e.text or "") for e in events if e.kind == "text")

    runner.run(exercise())
