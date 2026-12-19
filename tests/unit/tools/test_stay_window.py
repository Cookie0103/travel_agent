from datetime import date
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.travel_request import RequestPatch, TravelRequest, apply_request_patch
from backend.services.travel import RequestUpdate, TravelService
from backend.tools.stay_window import DEFINITION, resolve

pytestmark = pytest.mark.asyncio
CTX = RunContext(uuid4())
TRIP = TravelRequest.model_validate(
    {
        "revision": 3,
        "city": "福冈",
        "start_date": "2027-03-26",
        "end_date": "2027-04-05",
        "adults": 2,
        "rooms": 1,
        "hard_constraints": ["房型：禁烟"],
        "segments": [
            dict(
                city="福冈",
                arrive="2027-03-26",
                depart="2027-04-01",
                hotel_search_location="博多站",
            ),
            dict(
                city="长崎", arrive="2027-04-01", depart="2027-04-05", hotel_search_location="滨町"
            ),
        ],
    }
)
ARGS: dict[str, object] = dict(
    expected_revision=3, mode="apply", boundary="transfer", day="2027-03-31"
)


def service(text: str) -> Mock:
    travel = Mock(spec=TravelService)
    travel.read_request = AsyncMock(return_value=TRIP)
    travel.trusted_user_text = AsyncMock(return_value=text)
    travel.travel_today.return_value = date(2027, 1, 1)

    def apply(
        context: RunContext, patch: RequestPatch, *, source: str, explicit_fields: tuple[str, ...]
    ) -> RequestUpdate:
        assert context == CTX and source == "conversation" and explicit_fields == ("segments",)
        assert patch.set_fields.model_fields_set == {"segments"} and not patch.clear
        updated, changed = apply_request_patch(TRIP, patch, travel.travel_today())
        return RequestUpdate(updated, tuple(sorted(changed)))

    travel.patch_request = AsyncMock(side_effect=apply)
    return travel


@pytest.mark.parametrize(
    ("text", "boundary", "day", "nights"),
    [
        ("请将首日改到２０２７年３月２８日，其他不改。", "arrival", "2027-03-28", [4, 4]),
        ("现在把福冈退房、长崎入住改到三月三十一号", "transfer", "2027-03-31", [5, 5]),
        (
            "航班取消了，请把到福冈的日子改为3月28日，别改其他，不要查。",
            "arrival",
            "2027-03-28",
            [4, 4],
        ),
        (
            "航班被取消，先不订票，请将回程改到4月6号，其他条件不用调整。",
            "departure",
            "2027-04-06",
            [6, 5],
        ),
        ("帮我把换城日改成 2027-03-31", "transfer", "2027-03-31", [5, 5]),
        ("把回程改为4/3，原来的房型别改。", "departure", "2027-04-03", [6, 2]),
        ("麻烦更新离开长崎的日期，二〇二七年四月六日。", "departure", "2027-04-06", [6, 5]),
    ],
)
async def test_only_one_boundary_can_be_changed(
    text: str, boundary: str, day: str, nights: list[int]
) -> None:
    travel = service(text)
    result = await resolve(travel, CTX, ARGS | dict(boundary=boundary, day=day))
    assert DEFINITION.kind == "state" and DEFINITION.name == "resolve_stay_dates"
    assert not result.code and result.data["status"] == "applied"
    assert result.data["request_revision"] == 4 and result.data["total_nights"] == sum(nights)
    rows = result.data["segments"]
    assert isinstance(rows, list) and [r["nights"] for r in rows] == nights
    assert rows[0]["depart"] == rows[1]["arrive"]
    assert f"合计{sum(nights)}晚" in str(result.data["message"])
    travel.trusted_user_text.assert_awaited_once_with(CTX)
    travel.patch_request.assert_awaited_once()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "请把换城日改到3月30号",
        "请把换城日改到4月30号",
        "请把换城日改到2028年3月31号",
        "请把换城日改到31号",
        "请把返程日改到3月31号",
        "请把换城和返程都改到3月31号",
        "换城日改到3月31日或4月2日，没定",
        "帮我把换城改到3月31号或30号",
        "换城改到3月31号，先算一下",
        "若把换城改到3月31日，几晚？",
        "假定换城改到3月31日，怎么算？",
        "想问问，换城改到3月31日行吗？",
        "可否把换城改到3月31号？先给我看看。",
        "换城改到3月31日，不存。",
        "别帮我把换城改到3月31日。",
        "请把换城改到3月31日，等一下，撤回。",
        "请把换城改到3月31日，取消这次修改。",
        "朋友说‘请把换城日改到3月31号’。",
        "对方现在把换城日改到3月31号。",
        "请把换城改到3月31日吗？",
        "换城是3月31日，请别改其他。",
        "请把换城日改成明年3月31日。",
        "请把换城日改成2028年的3月31日。",
        "请把换城日改成二零二八年的三月三十一日。",
        "请把换城改成三月三十一日或者三十日。",
        "请把换城改到3月31号，不要落实到表上。",
        "朋友把换城日改到3月31号。",
        "换城是3月31日，请更新返程信息。",
        "3月31日换城，我今天改一下酒店备注。",
        "请帮我保存换城方案，3月31日是同事的航班。",
    ],
)
async def test_no_write_without_unique_authorized_date_and_boundary(text: str) -> None:
    travel = service(text)
    result = await resolve(travel, CTX, ARGS)
    assert result.code == "blocked"
    travel.patch_request.assert_not_awaited()


async def test_preview_and_recall_use_stored_revision_and_never_write() -> None:
    travel = service("假如换城改到3月31号怎么算？先不要更新。")
    preview = await resolve(travel, CTX, ARGS | {"mode": "quote"})
    assert preview.data["status"] == "quoted" and preview.data["request_revision"] == 3
    recall = await resolve(travel, CTX, dict(expected_revision=3, mode="keep", boundary="none"))
    assert recall.data["status"] == "unchanged"
    assert preview.data["segments"] != recall.data["segments"]
    assert preview.data["total_nights"] == recall.data["total_nights"] == 10
    travel.patch_request.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [
        {"expected_revision": False},
        {"expected_revision": "3"},
        {"mode": "keep"},
        {"day": None},
        {"day": "2027-02-30"},
        {"day": 1800000000},
        {"day": "3月31号"},
        {"boundary": "none"},
        {"user_text": "请把换城改到3月31号"},
        {"city": "东京"},
    ],
)
async def test_invalid_input_is_rejected_before_writing(changes: dict[str, object]) -> None:
    travel = service("换城改到3月31号")
    result = await resolve(travel, CTX, ARGS | changes)
    assert result.code == "validation"
    travel.patch_request.assert_not_awaited()


async def test_revision_and_segments_must_match_before_calculation() -> None:
    travel = service("请把换城改到3月31号")
    for mode in ("apply", "quote"):
        result = await resolve(travel, CTX, ARGS | {"mode": mode, "expected_revision": 1})
        assert result.code == "conflict"
    travel.read_request.return_value = TRIP.model_copy(update={"segments": None})
    assert (await resolve(travel, CTX, ARGS)).code == "validation"
    travel.patch_request.assert_not_awaited()


async def test_no_implicit_year_rollover_at_new_year() -> None:
    travel = service("请将抵达日改到12月30日")
    travel.read_request.return_value = TravelRequest.model_validate(
        {
            "revision": 3,
            "city": "福冈",
            "start_date": "2028-01-01",
            "end_date": "2028-01-09",
            "segments": [
                dict(city="福冈", arrive="2028-01-01", depart="2028-01-05"),
                dict(city="长崎", arrive="2028-01-05", depart="2028-01-09"),
            ],
        }
    )
    result = await resolve(travel, CTX, ARGS | dict(boundary="arrival", day="2027-12-30"))
    assert result.code == "blocked"
    travel.patch_request.assert_not_awaited()


async def test_general_update_needs_positive_multistop_authorization() -> None:
    from backend.domain.travel_request import ConversationRequestPatch
    from backend.tools.stay_window import allow_general_patch

    message = "3月27日到福冈，4月1日去长崎，4月6号离开长崎。请重新规划行程。"
    rows = TRIP.model_dump(mode="json")["segments"]
    rows[0]["arrive"] = "2027-03-27"
    rows[1]["depart"] = "2027-04-06"

    def request() -> ConversationRequestPatch:
        return ConversationRequestPatch.model_validate(
            dict(expected_revision=3, set=dict(segments=rows), explicit_fields=["segments"])
        )

    assert allow_general_patch(request(), message, TRIP, ("segments",))
    assert not allow_general_patch(request(), message, TRIP, ())
    for text in (
        "假如" + message,
        message + "请别改日期。",
        message + "酒店不用查，刚才我说错了，千万别改。",
        message + "酒店等我确认再排。",
        message.replace("重新规划行程", "只试算"),
        message.replace("6号", "7号"),
        message.replace("福冈", "东京"),
    ):
        assert not allow_general_patch(request(), text, TRIP, ("segments",))
    rows[1]["depart"] = "2027-04-05"
    assert not allow_general_patch(request(), message.replace("6号", "5号"), TRIP, ("segments",))


@pytest.mark.parametrize(
    "text",
    [
        "原日期完全不改，别再给我出改期方案。",
        "换城改3月31日还是4月2日尚未确定。",
        "只想知道返程改3月31日。",
        "3月31日换城的方案作废，别动。",
        "我打算稍后决定是否换城。",
        "请把换城改到3月31日，先别给我预览。",
        "换城改到3月31日只是假设，先别修改。",
        "换城改到3月31日，先只算下几晚。",
        "请把换城改到3月30日。",
    ],
)
async def test_no_unrequested_card(text: str) -> None:
    travel = service(text)
    for mode in ("prepare", "apply"):
        out = await resolve(travel, CTX, ARGS | {"mode": mode}, preview_on_refusal=True)
        assert out.code == "blocked" and "component" not in out.data
    travel.patch_request.assert_not_awaited()


@pytest.mark.parametrize(
    ("utterance", "boundary"),
    [
        ("只改计划，换城改到3月31日。订单别动。", "transfer"),
        ("只更新计划，3月31号从福冈搬到长崎住，机票和酒店都别动。", "transfer"),
        ("行程改一下，3月31日退福冈、住长崎，两头别动。", "transfer"),
        ("把行程开头调整成3月31日住进福冈，别动订单。", "arrival"),
        ("计划里第一天改到3月31号，订的东西都别动。", "arrival"),
        ("改下行程，3月31号到福冈，别动订单。", "arrival"),
    ],
)
async def test_protected_orders_do_not_veto_read_only_preview(
    utterance: str, boundary: str
) -> None:
    travel = service(utterance)
    arg = ARGS | dict(mode="prepare", boundary=boundary)
    out = await resolve(travel, CTX, arg, scoped_preview=True)
    assert out.data.get("status") == "needs_confirmation"
    segments = out.data["segments"]
    assert isinstance(segments, list) and len(segments) == 2
    travel.patch_request.assert_not_awaited()


@pytest.mark.parametrize(
    "message",
    [
        "我之前说过改换城到3 月 31 号，这条取消，维持原状。",
        "先前说要改换城到3月31日，现已取消这次变更。",
        "计划换城改到3月31日。上面的指示撤掉，按原来的走。",
        "我原先想改换城到3月31日，最后决定还是不变了。",
        "计划换城改到3月31日，别动订单，别给我改期方案。",
        "计划换城改到3月31日，别动订单，这个决定撤销。",
        "计划换城改到3月31日，别动订单和计划。",
        "计划换城改到3月31日，别动酒店，原计划不要动。",
        "计划换城改到3月31日，先不动计划，别动订单。",
        "如果计划里换城改到3月31日，别动订单。",
        "计划里的换城不改，3月31日到福冈，别动订单。",
        "计划换城改到3月31日还是4月1日，别动订单。",
        "订单别动。换城改到3月31日只试算。",
        "订单别动。别动计划里换城改到3月31日这个备选。",
        "只问3月31日换城的住宿晚数，订单别动。",
        "换城改到3月31日，订单别动。先等我确认再说。",
        "订单别动。我同事写的：请把换城改到3月31日。",
        "把换城改到3月31日，订单别动，但长崎入住时间不能变。",
    ],
)
async def test_protection_scope_cannot_override_cancellation_or_locked_boundary(
    message: str,
) -> None:
    travel = service(message)
    out = await resolve(travel, CTX, ARGS | dict(mode="prepare"), scoped_preview=True)
    assert out.code == "blocked" and "component" not in out.data
    travel.patch_request.assert_not_awaited()


@pytest.mark.parametrize(
    ("message", "boundary", "day", "allowed"),
    [
        ("请把首站退房改到3月31日，订单别动。", "arrival", "2027-03-31", False),
        ("请把第二城退房改到4月4日，订单别动。", "transfer", "2027-04-04", False),
        ("请把第二城退房改到4月4日，订单别动。", "departure", "2027-04-04", True),
        ("计划换城确认调整到3月31日，现有订单别动。", "transfer", "2027-03-31", True),
        ("计划换城确认调整到3月31日，订单先别动。", "transfer", "2027-03-31", True),
        ("3月31日换城，我今天改一下酒店备注。订单别动。", "transfer", "2027-03-31", False),
        ("换城改到3月31日，别动订单，原计划不动。", "transfer", "2027-03-31", False),
        ("若把换城改到3月31日，几晚？订单别动。", "transfer", "2027-03-31", False),
        ("别帮我把换城改到3月31日。订单别动。", "transfer", "2027-03-31", False),
    ],
)
async def test_preview_intent_is_bound_to_the_selected_event(
    message: str, boundary: str, day: str, allowed: bool
) -> None:
    travel = service(message)
    for mode in ("prepare", "apply"):
        out = await resolve(
            travel,
            CTX,
            ARGS | dict(mode=mode, boundary=boundary, day=day),
            scoped_preview=True,
            preview_on_refusal=True,
        )
        assert (out.data.get("status") == "needs_confirmation") == allowed
    travel.patch_request.assert_not_awaited()
