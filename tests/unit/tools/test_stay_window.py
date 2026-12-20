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


@pytest.mark.parametrize(
    "tail",
    [
        "订单全留着别改",
        "别下单、别改订单",
        "你别订也别改订",
        "别动单、不查房、不排日程",
        "机票订单我自己处理，别动哦",
    ],
)
async def test_protected_orders_only_rescue_previews(tail: str) -> None:
    from scripts.live.stream import order_scope

    travel = service(f"请把计划里的换城日期改为3月31日。{tail}。")
    args = dict(ARGS, mode="prepare")
    assert (await resolve(travel, CTX, args, scoped_preview=True)).code == "blocked"
    result = await resolve(travel, CTX, args, scoped_preview=True, order_scope=order_scope())
    assert result.data["status"] == "needs_confirmation"
    assert (
        await resolve(travel, CTX, ARGS, scoped_preview=True, order_scope=order_scope())
    ).code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    "tail",
    [
        "订单和入住时间都别动",
        "订单我自己处理，行程也别动",
        "订单全留着别改，但日期也别改",
        "别改订房单和行程",
        "订单我自己处理。不过别动哦",
        "你别改订单。先别改计划",
        "订单和计划都不动",
        "订单全留着别改。这条作废",
        "不要改订单，等我批准再改",
        "别动单和日期",
        "别动订单、计划",
        "计划、订单别动",
        "别动订单、入住时间",
        "别动单、行程也不许改",
        "别改预订记录，计划也不许变",
    ],
)
async def test_order_scope_preserves_veto(tail: str) -> None:
    from scripts.live.stream import order_scope

    travel = service(f"请把计划里的换城日期改为3月31日。{tail}。")
    result = await resolve(
        travel, CTX, dict(ARGS, mode="prepare"), scoped_preview=True, order_scope=order_scope()
    )
    assert result.code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    ("text", "accept"),
    [
        ("请把换城日从4月1日改到3月31日。请取消刚才的请求。", False),
        ("请把换城日从4月1日改到3月31日。我反悔了。", False),
        ("请把换城日从4月1日改到3月31日。上条指令无效。", False),
        ("4月1日换城。请把换城那天的复诊改到3月31日。", False),
        ("4月1日换城。请把换城那天的晚餐改到3月31日。", False),
        ("请把换城日从4月1日改到3月31日。更正，换城选4月2日的航班。", False),
        ("请把换城日从4月1日改到3月31日。再把返程定在4月6日航班。", False),
        ("请把换城日从4月1日改到3月31日。计划和订单都照旧。", False),
        ("请把换城日从4月1日改到3月31日。第二站入住和订单都保持原样。", False),
        ("请把换城日从4月1日改到3月31日。保留原有计划和订单。", False),
        ("请把换城日从4月1日改到3月31日。取消改期。", False),
        ("家里3月30日复诊。请把换城日从4月1日改到3月31日，订单保留。", True),
        ("原来4月1日换城。麻烦把福冈转去长崎那天提前至3月31日。", True),
        ("活动是3月30日，给我把行程里的换城日改成3月31日。", True),
        ("换城日从3月30日改到3月31日。", False),
        ("请把换城日从3月30日改到3月31日。", False),
        ("请把换城日从4月1日改到3月31日或4月2日。", False),
        ("请把换城日从4月1日改到3月31日。再把返程挪到4月6日。", False),
        ("请把换城日从4月1日改到3月31日。等我批准再办。", False),
        ("请把换城日从4月1日改到3月31日。订单和行程都别动。", False),
        ("请把换城日从4月1日改到3月31日。先别确认。", False),
        ("请把换城日从4月1日改到3月31日。还有个3月28号。", False),
        ("请把换城日从4月1日改到3月31日。不是这天，改成4月2日。", False),
        ("请把换城日从4月1日改到3月31日。现在只试算。", False),
        ("请把退房日从4月5日改到3月31日。", False),
        ("请把换城日从4月1日改到3月30日。3月31号有活动。", False),
        ("3月31日复诊，家人要求我把换城日改到4月2日。", False),
    ],
)
@pytest.mark.parametrize("command", [False, True])
async def test_date_binding_is_preview_only(text: str, accept: bool, command: bool) -> None:
    from scripts.live.stream import order_scope

    travel = service(text)
    for mode in ("prepare", "apply", "quote"):
        args = dict(ARGS, mode=mode)
        original = await resolve(travel, CTX, args, scoped_preview=True, order_scope=order_scope())
        assert original.code == "blocked"
        result = await resolve(
            travel,
            CTX,
            args,
            scoped_preview=True,
            order_scope=order_scope(bind=True, command=command),
        )
        if accept and mode == "prepare":
            assert result.data["status"] == "needs_confirmation"
        else:
            assert result.code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    ("message", "ok"),
    [
        ("2027年这趟原来4月1日换城，麻烦现在改到3月31日。", True),
        ("3月26号到福冈。请把换城从4月1号提到3月31日，5号从长崎退房照旧。", True),
        ("活动是3月30日。换城日原定4月1日，帮我改到3月31号。", True),
        ("原定4月2号换城，帮我改到3月31号。", False),
        ("换城日原定4月1日，他叫我改到3月31号。", False),
        ("原定4月1号换城，不过请帮我把晚餐改到3月31日。", False),
        ("2028年那趟，换城原来4月1日，帮我改到3月31日。", False),
        ("3月26号去福冈。请把换城从4月1号改到31日。", False),
        ("请把换城从4月1号改到3月31号或2号。", False),
        ("请把换城从4月1日改成3月31日，另一处退房改成6日。", False),
        ("换城日原定4月1日，帮我改到3月31号。等等，这事我再想想。", False),
        ("4月1日换城，帮我改到3月31号。只是假设。", False),
    ],
)
async def test_command_scope_never_infers_a_target_from_a_partial_date(
    message: str, ok: bool
) -> None:
    from scripts.live.stream import order_scope

    travel = service(message)
    for mode in ("prepare", "apply", "quote"):
        result = await resolve(
            travel,
            CTX,
            dict(ARGS, mode=mode),
            scoped_preview=True,
            order_scope=order_scope(command=True),
        )
        if ok and mode == "prepare":
            assert result.data["status"] == "needs_confirmation"
        else:
            assert result.code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    "suffix",
    [
        "还是按原计划",
        "还是照旧",
        "还是1号",
        "换城还是1号",
        "改回1号",
        "请取消",
        "照旧",
        "取消吧",
        "不改了",
    ],
)
async def test_command_scope_rejects_late_undo(suffix: str) -> None:
    from scripts.live.stream import order_scope

    travel = service("4月1日换城，帮我改到3月31号。" + suffix + "。")
    out = await resolve(
        travel,
        CTX,
        dict(ARGS, mode="prepare"),
        scoped_preview=True,
        order_scope=order_scope(command=True),
    )
    assert out.code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    ("message", "excerpt", "boundary", "day"),
    [
        (
            "别动已有订单。麻烦把福冈入住从3月26日往后挪到3月27日，去长崎和离开的日期照旧。景点先不排。",
            "把福冈入住从3月26日往后挪到3月27日",
            "arrival",
            "2027-03-27",
        ),
        (
            "会议到4月2日。请把换城从4月1日推迟到3号，别订房。",
            "请把换城从4月1日推迟到3号",
            "transfer",
            "2027-04-03",
        ),
        (
            "把最后退房日改为4月6日，4月1日照常去长崎。",
            "把最后退房日改为4月6日",
            "departure",
            "2027-04-06",
        ),
    ],
)
async def test_exact_read_only_evidence(
    message: str, excerpt: str, boundary: str, day: str
) -> None:
    travel = service(message)
    for mode in ("prepare", "quote"):
        args = dict(ARGS, mode=mode, day=day, boundary=boundary, evidence=excerpt)
        out = await resolve(travel, CTX, args, evidence_preview=True)
        assert out.code is None
        assert (out.data.get("component") == "stay_preview") == (mode == "prepare")
        assert (await resolve(travel, CTX, dict(args, mode="apply"), evidence_preview=True)).code
        assert (await resolve(travel, CTX, args)).code
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    "tail",
    [
        "还是按原计划",
        "撤回刚才的请求",
        "只试算，不改",
        "别动订单和行程",
        "不改了",
        "请取消",
        "算了",
        "还是1号",
        "照旧",
        "以上作废",
        "更正，改到4月2日",
        "或4月2号",
        "等我确认再改",
        "还是照旧",
        "别保存",
    ],
)
async def test_evidence_cannot_crop_veto(tail: str) -> None:
    quote = "请把换城日改成3月31日"
    travel = service(quote + "。" + tail)
    out = await resolve(
        travel, CTX, dict(ARGS, mode="prepare", evidence=quote), evidence_preview=True
    )
    assert out.code == "blocked"
    travel.patch_request.assert_not_called()


async def test_evidence_is_not_authority() -> None:
    quote = "请把换城日从4月1日改成3月31日"
    travel = service(quote)
    args = dict(ARGS, mode="prepare", evidence=quote)
    for patch in (
        dict(evidence="改到3月31号"),
        dict(boundary="arrival"),
        dict(day="2027-04-02"),
        dict(day="2028-03-31"),
        dict(expected_revision=1),
    ):
        assert (await resolve(travel, CTX, args | patch, evidence_preview=True)).code
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    "suffix",
    [
        "。长崎入住时间不能变",
        "。换城日照旧",
        "。别动订单、入住时间",
        "。换城日不变",
        "。别动日期和订单",
    ],
)
async def test_evidence_preserves_user_locks(suffix: str) -> None:
    quote = "请把换城日改到3月31日"
    travel = service(quote + suffix)
    out = await resolve(
        travel, CTX, dict(ARGS, mode="prepare", evidence=quote), evidence_preview=True
    )
    assert out.code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    ("message", "boundary", "day", "mode"),
    [
        ("把首站退房改到3月31日", "arrival", "2027-03-31", "prepare"),
        ("把第二城退房改到4月4日", "transfer", "2027-04-04", "prepare"),
        ("3月31日要开会，换城改到4月2日。", "transfer", "2027-03-31", "quote"),
        ("我提到过3月31日换城", "transfer", "2027-03-31", "prepare"),
        ("3月31日换城，我今天改一下酒店备注。", "transfer", "2027-03-31", "prepare"),
        ("2028年那趟，换城原来4月1日，帮我改到3月31日。", "transfer", "2027-03-31", "prepare"),
    ],
)
async def test_reject_unrelated_evidence(message: str, boundary: str, day: str, mode: str) -> None:
    travel = service(message)
    out = await resolve(
        travel,
        CTX,
        dict(ARGS, mode=mode, evidence=message, boundary=boundary, day=day),
        evidence_preview=True,
    )
    assert out.code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    "text",
    [
        "不要把换城日改到3月31日",
        "3月31日换城，别改订单。",
        "请把换城日从4月1日改到3月31日。上条指令无效。",
        "请把换城日从3月30日改到3月31日。",
        "请把换城和返程都改到3月31号",
        "换城是3月31日，请更新返程信息。",
    ],
)
async def test_quoted_stay_cannot_override_intent(text: str) -> None:
    travel = service(text)
    args = dict(ARGS, mode="prepare", evidence=text.removeprefix("不要"))
    result = await resolve(travel, CTX, args, evidence_preview=True)
    assert result.code == "blocked"
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    ("mode", "status"), [("prepare", "needs_confirmation"), ("quote", "quoted")]
)
async def test_check_database_date_and_prompt_without_write(mode: str, status: str) -> None:
    travel = service("请把换城日从4月1日改成3月31日")
    args = dict(ARGS, mode=mode, previous_day="2027-04-01")
    result = await resolve(travel, CTX, args, evidence_preview="delta")
    assert result.code is None and result.data["status"] == status
    assert result.data["request_revision"] == 3
    assert result.data["total_nights"] == 10
    assert ("component" in result.data) == (mode == "prepare")
    travel.patch_request.assert_not_called()


async def test_date_difference_does_not_authorize_or_fall_back() -> None:
    travel = service("请把换城日从4月1日改成3月31日")
    args = dict(ARGS, mode="prepare", previous_day="2027-04-01")
    assert (await resolve(travel, CTX, ARGS, evidence_preview="delta")).code == "validation"
    assert (await resolve(travel, CTX, args)).code == "validation"
    assert (await resolve(travel, CTX, args, evidence_preview=True)).code == "validation"
    for patch in (
        dict(mode="apply"),
        dict(mode="apply", previous_day=None),
        dict(mode="keep", boundary="none", day=None),
        dict(previous_day=None),
        dict(previous_day="2027-04-02"),
        dict(evidence="改到3月31日"),
        dict(expected_revision=2),
        dict(day="2027-03-30"),
    ):
        assert (await resolve(travel, CTX, args | patch, evidence_preview="delta")).code
    travel.patch_request.assert_not_called()


@pytest.mark.parametrize(
    "message,day",
    [
        ("请把换城日改到3月31日。请取消。", "2027-03-31"),
        ("把换城日改到3月31日。计划和订单都照旧。", "2027-03-31"),
        ("请把换城日改到3月31日。先别给我出卡。", "2027-03-31"),
        ("3月31日同事换城。帮我改下行程，4月2号才搬去长崎。", "2027-03-31"),
        ("请把换城日改到4月5日。", "2027-04-05"),
        ("请把换城日改到4月2号，3月31号有晚宴。", "2027-03-31"),
    ],
)
async def test_preview_has_one_common_veto_across_optional_inputs(message: str, day: str) -> None:
    travel = service(message)
    for extra in (
        {},
        {"evidence": message},
        {"previous_day": "2027-04-01"},
        {"previous_day": "2027-04-01", "evidence": message},
    ):
        result = await resolve(
            travel, CTX, dict(ARGS, mode="prepare", day=day) | extra, evidence_preview="delta"
        )
        assert result.code == "blocked", extra
    travel.patch_request.assert_not_called()


async def test_recheck_may_only_rescue_a_verified_preview_not_an_apply() -> None:
    from backend.tools.skill_config import REVIEWED_RECHECK, SkillConfig

    cfg = SkillConfig(
        allow_turn_pause=True,
        pause_after_update=True,
        stay_window=True,
        scoped_preview=True,
        evidence_preview="delta",
        recheck=REVIEWED_RECHECK,
    )
    dsn = "postgresql://localhost/travel_agent_eval_" + uuid4().hex
    cfg.authorize(evaluation=True, dsn=dsn)
    with pytest.raises(ValueError):
        cfg.authorize(evaluation=False, dsn=dsn)
    for patch in (dict(evidence_preview=True), dict(recheck=("summary",))):
        with pytest.raises(ValueError):
            cfg.model_copy(update=patch).authorize(evaluation=True, dsn=dsn)
    text = "请把换城日从4月1日改到3月31日，实际预订别动。"
    args = dict(ARGS, mode="prepare", previous_day="2027-04-01")
    travel = service(text)
    control = await resolve(travel, CTX, args, evidence_preview="delta")
    assert control.code == "blocked" and control.detail == ("unverified_change",)
    candidate = await resolve(travel, CTX, args, evidence_preview="delta", recheck=REVIEWED_RECHECK)
    assert candidate.data["status"] == "needs_confirmation"
    assert candidate.detail == ("recovered_preview",)
    assert "recovered_preview" not in str(candidate.model_payload())
    for extra in (
        dict(mode="apply"),
        dict(day="2027-04-02"),
        dict(expected_revision=1),
        dict(previous_day=None),
        dict(evidence="不存在的引文"),
    ):
        assert (
            await resolve(
                travel, CTX, args | extra, evidence_preview="delta", recheck=REVIEWED_RECHECK
            )
        ).code
    travel.patch_request.assert_not_called()
