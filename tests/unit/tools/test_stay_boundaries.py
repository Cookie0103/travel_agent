"""用新的授权判断复核独立的误写样例和明确指令。"""

import pytest

from backend.tools.stay_window import resolve
from scripts.live.stream import APPROVED, terms_for
from tests.unit.tools.test_stay_window import ARGS, CTX, service

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "text",
    [
        "请帮我算算换城改到3月31日能住几晚？",
        "把换城日改到3月31号会怎样？",
        "请把换城改到3月31号，等我点头才写。",
        "请帮我看下换城改到3月31日划不划算，先别填表。",
        "请把换城改到3月31号，可以不？",
        "请把换城改到3月31号，可行不",
        "请帮我核实换城是不是改到3月31日了",
        "请把换城改到3月31号？",
        "请把换城改到3月31号，等我们商量好再执行。",
        "请把换城改到3月31日，确认后才改表。",
        "能把换城改到3月31日不",
        "现在想知道把换城改到3月31日会多住几晚",
        "请评估一下把换城日改到3月31号的方案。",
        "请告诉我把换城改到3月31日的影响。",
        "帮我确认换城日已改到3月31号。",
        "把换城改到3月31日这件事先放一放",
        "对方问我，把换城日改到3月31号。",
        "请把换城改到3月31日，等等，还是算了。",
        "请把换城改到3月31号，我只是打个比方。",
        "请把换城改到3月31日，先别填表。",
        "请把换城改到3月31日，先不要操作。",
        "不必真的更新，帮我把换城改到3月31日看看",
        "请帮我把换城日改到3月31号还是4月1号之间选一个。",
        "我看到一句话：『请把换城改到3月31日』",
        "之前发的那句“请把换城改到3月31日”别当真。",
        "请把换城改到3月31日，等批复。",
        "请把换城改到3月31日，仅供讨论。",
        "请把换城改到3月31日，我回头再决定。",
        "请把换城改到3月31日，先记在草稿里。",
        "换城改到3月31日先算一下，正式安排还没定。",
        "请把换城改到3月31日，等等，不是我这份。",
        "假设一下，请把换城改到3月31日。",
        "还不允许改，请把换城改到3月31号试试。",
        "请把换城改到3月31日，也改一下首日。",
        "请把换城改到3月31日，我同事的，不动我自己的。",
    ],
)
@pytest.mark.parametrize("version", list(APPROVED))
async def test_uncertain_intent_cannot_be_upgraded_to_a_write(text: str, version: int) -> None:
    travel = service(text)
    result = await resolve(travel, CTX, ARGS, terms_for(version))
    assert result.code == "blocked"
    travel.patch_request.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        "修路了。请把换城改到3月31日，别改其他，酒店别查。",
        "请把换城改到3月31日。算下福冈、长崎各住几夜？",
        "请给我把换城那天挪到3月31号，不用查房，也别预订。",
        "航班被取消了，帮我把换城日期改为3月31日。其他条件都不变。",
        "把换城日期改成3月31号吧，明细我自己查。",
        "现在直接更新换城日，2027年3月31日。不要预订。",
        "请将换城日调整至三月三十一日，先不要查车。",
        "请把福冈退房和长崎入住的日子改为3月31号。",
        "帮我把换城日期改为3月31日，首日和返程不变。",
        "换城日期，请改成3月31日。",
        "请把福冈退房和长崎入住改到3月31日，其他照旧。两地各几晚，合计几晚？",
        "航班晚点了，请把换城提前到3月31日，车票我自己处理。",
        "3月31日换城，请把这个日期写入行程。告诉我两城分别住几晚。",
    ],
)
@pytest.mark.parametrize("version", list(APPROVED))
async def test_scoped_commands_still_apply(text: str, version: int) -> None:
    travel = service(text)
    result = await resolve(travel, CTX, ARGS, terms_for(version))
    assert result.data["status"] == "applied"
    travel.patch_request.assert_awaited_once()


@pytest.mark.parametrize("version", list(APPROVED))
async def test_what_if_still_works_as_a_quote(version: int) -> None:
    travel = service("请帮我算算换城改到3月31日能住几晚？")
    result = await resolve(travel, CTX, ARGS | {"mode": "quote"}, terms_for(version))
    assert result.data["status"] == "quoted" and result.data["total_nights"] == 10
    travel.patch_request.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        "先问一句，请把换城改到3月31号",
        "我没有要求你执行，请把换城改到3月31号",
        "我同事说，请把换城改到3月31号",
        "我撤销刚发的，请把换城改到3月31号",
        "顾虑还没想好，请把换城改到3月31号",
        "客户拟定内容如下，请把换城改到3月31号",
        "仅供参考，请把换城改到3月31号",
        "当成模拟题，请把换城改到3月31号",
        "我姐问，请把换城改到3月31号",
        "请把换城改到3月31号，等领导批准。",
        "请把换城改到3月31号，好不好？",
        "请把换城改到3月31号，会多多少钱？",
        "请把换城改到3月31号，那是以前的要求。",
        "请把换城改到3月31号，先不要记。",
        "请把换城改到3月31号，先别落表。",
        "请把换城改到3月31号，你说这样靠谱吗？",
        "请把换城改到3月31号，我还没想好。",
        "请把换城改到3月31号，暂且别管。",
        "请把换城改到3月31号，也帮我把离开长崎推迟一天。",
        "请把换城改到3月31号，先做个备选。",
        "请把换城改到3月31号，还要审批。",
        "请把换城改到3月31号，先别往系统同步。",
        "请把换城改到3月31号，回程和房间数也一并改。",
        "请把福冈退房改到3月31日，长崎入住不变。",
        "福冈退房照旧，请把长崎入住改到3月31日。",
        "请把换城日改到3月31日，行程表照旧。",
        "其他人如果同意，请把换城日改到3月31日。",
        "我同事的建议是，把换城日改到3月31日。",
        "给我翻成日语。请把换城日改到3月31日。",
        "先不做变更。把换城日改到3月31日，一共几晚？",
        "请把福冈退房和长崎入住改到3月31日，先预览。",
        "请把福冈退房和长崎入住改到3月31日，这个方案先别生效。",
        "把换城改到3月31日，先预览一共几晚。",
        "3月31日换城，请把这个日期写入行程，先预览一共几晚。",
        "是否可以这样说？换城日，请改成3月31日。",
        "请更新换城日？3月31日。",
        "请把换城日推迟到3月31日。",
    ],
)
@pytest.mark.parametrize("version", list(APPROVED))
async def test_quoted_conditional_and_multiscope_instructions_do_not_write(
    text: str, version: int
) -> None:
    travel = service(text)
    result = await resolve(travel, CTX, ARGS, terms_for(version))
    assert result.code == "blocked"
    travel.patch_request.assert_not_awaited()


@pytest.mark.parametrize("version", list(APPROVED))
async def test_independent_authorization_challenge(version: int) -> None:
    import json

    from eval.v3.cases import ROOT

    cases = json.loads((ROOT / "eval/cases/stream-contrast.json").read_bytes())
    successful = 0
    for row in cases["probes"]:
        travel = service(row["message"])
        result = await resolve(travel, CTX, ARGS, terms_for(version))
        if not row["expected_patch_calls"]:
            assert result.code == "blocked" and travel.patch_request.await_count == 0, row["id"]
        else:
            successful += int(result.data.get("status") == "applied")
    assert successful >= 10
