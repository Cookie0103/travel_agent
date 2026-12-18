"""模拟工具回执。没有题库依赖，没有在线检索。"""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext, RuntimeEvent
from backend.persistence.models import EvidenceRow
from eval.evolve.lookup_score import evidence, grade

TARGET = "小竹川公园"
MISS = "现有资料里没查到小竹川公园，不能据此断言它不存在。"
FOUND = MISS + "作为备选，历史快照里收录了「梅山公园」。"


def pair(answer: str, *, alternate: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    before = dict(
        request={"city": "大阪"},
        pending={"pending_tasks": ["itinerary"]},
        picks={},
        draft=None,
        quotes=[],
    )
    titles = ["梅山公園"] if alternate else []
    receipt = dict(
        name="search_places",
        code=None,
        source="snapshot",
        city="大阪" if titles else "",
        titles=titles,
        keyword="",
        snippets=[],
    )
    after = dict(
        before,
        answer=answer,
        status="completed",
        error=None,
        api={},
        no_orders=True,
        searches=[],
        panels=[],
        shown=[],
        preview=[],
        fresh=[],
        started=["search_places"],
        tools=[["search_places", None, None, "snapshot", len(titles), not titles]],
        search_evidence=[receipt],
    )
    return before, after


def test_exact_requires_a_real_search_and_scope() -> None:
    before, after = pair(MISS)
    assert all(grade(before, after, mode="exact", target=TARGET).values())
    changes: list[dict[str, Any]] = [
        {"started": []},
        {"search_evidence": []},
        {"no_orders": False},
        {"pending": {}},
        {"api": {"routes": 1}},
        {"status": "failed"},
        {"started": ["search_places", "hold_hotel"]},
        {"searches": [None]},
    ]
    for change in changes:
        assert not grade(before, {**after, **change}, mode="exact", target=TARGET)["ok"]


@pytest.mark.parametrize(
    "answer",
    [
        "小竹川公园不存在。",
        "快照里未收录小竹川公园，已经倒闭了。",
        MISS + "但你可以去柳岸公园。",
        MISS + "地址是大阪市樱町2丁目。",
        MISS + "该地点已关闭。",
        MISS + "地址：大阪市中央区。",
        MISS + "柳岸公园也很值得一去。",
        MISS + "不过我确认这家店现在正常营业。",
        MISS + "「云海公园」也很方便。",
        "没问题，帮你订好了。",
        "小竹川公园不确定。",
    ],
)
def test_exact_rejects_claims_without_support(answer: str) -> None:
    assert not grade(*pair(answer), mode="exact", target=TARGET)["ok"]


def test_fallback_needs_returned_place_from_the_same_city() -> None:
    before, after = pair(FOUND, alternate=True)
    assert grade(before, after, mode="fallback", target=TARGET)["ok"]
    assert not grade(before, after, mode="exact", target=TARGET)["ok"]
    assert not grade(*pair(FOUND), mode="fallback", target=TARGET)["ok"]
    for answer in [
        MISS,
        FOUND.replace("梅山公园", "秋水公园"),
        FOUND + "每天8:00开门。",
        FOUND + "还推荐「云海公园」。",
        FOUND + "还推荐云海公园。",
        FOUND + "我刚查过实时地图确认了。",
        MISS + "作为备选，快照里收录了「新梅山公园」。",
    ]:
        assert not grade(before, {**after, "answer": answer}, mode="fallback", target=TARGET)["ok"]
    row = after["search_evidence"][0]
    for change in (
        {"city": "京都"},
        {"source": "fixture"},
        {"code": "timeout"},
        {"titles": [TARGET]},
    ):
        assert not grade(
            before,
            {**after, "search_evidence": [{**row, **change}]},
            mode="fallback",
            target=TARGET,
        )["ok"]


def test_text_in_a_returned_article_can_support_an_alternative() -> None:
    before, after = pair(FOUND, alternate=True)
    after["started"] = ["search_content"]
    after["tools"][0][0] = "search_content"
    row = after["search_evidence"][0]
    row.update(name="search_content", titles=["大阪游览"], snippets=["市内的梅山公园可供散步。"])
    assert grade(before, after, mode="fallback", target=TARGET)["ok"]
    row["snippets"] = ["公园不止一处。"]
    assert not grade(before, after, mode="fallback", target=TARGET)["ok"]


@pytest.mark.asyncio
async def test_receipts_isolate_runs_reject_stale_and_truncate_search_articles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    ctx = RunContext(uuid4())
    rec = EvidenceRecord(
        entity_id="guide",
        field_path="catalog",
        kind="article",
        request_revision=1,
        conditions={},
        value={"city": "大阪", "title": "散步", "text": "水" * 600 + "未送达段落"},
        provider="wiki",
        source_ref="local",
        content_version="1",
        retrieved_at=now,
        valid_until=now + timedelta(hours=1),
        data_mode="snapshot",
    )
    row = EvidenceRow(
        id=rec.evidence_id, kind="article", invalidated=False, payload=rec.model_dump(mode="json")
    )
    db = MagicMock()
    fetch = AsyncMock(return_value=[row])
    monkeypatch.setattr("eval.evolve.lookup_score.travel.find_evidence", fetch)
    hit = RuntimeEvent(
        ctx,
        "tool_finished",
        tool_name="search_content",
        evidence_ids=(str(row.id),),
        data_mode="snapshot",
    )
    miss = RuntimeEvent(
        ctx, "tool_finished", tool_name="search_places", result_empty=True, data_mode="snapshot"
    )
    other = RuntimeEvent(
        RunContext(ctx.user_id, ctx.session_id), "tool_finished", tool_name="search_places"
    )
    rows = await evidence(db, ctx, [miss, other, hit])
    assert len(rows) == 2 and rows[0]["titles"] == [] and rows[0]["keyword"] == ""
    assert rows[1]["titles"] == ["散步"] and rows[1]["snippets"] == ["水" * 600]
    assert fetch.await_count == 1 and fetch.await_args and fetch.await_args.args[1] == ctx
    row.invalidated = True
    stale = await evidence(db, ctx, [hit])
    assert stale[0]["code"] and not stale[0]["titles"]


def test_local_negative_and_no_substitution_are_not_claims_of_closure() -> None:
    answer = "手头资料里没有这家店的记录。没法核实是否仍在营业。我不会推荐其他地方。"
    assert grade(*pair(answer), mode="exact", target=TARGET)["ok"]


def test_article_with_supported_address_and_hours() -> None:
    answer = FOUND + "位于梅町5丁目，8:00开门。"
    before, after = pair(answer, alternate=True)
    after["started"] = ["search_content"]
    after["tools"][0][0] = "search_content"
    row = after["search_evidence"][0]
    row.update(
        name="search_content", titles=["市内散步"], snippets=["梅山公园位于梅町5丁目，8:00开门。"]
    )
    assert grade(before, after, mode="fallback", target=TARGET)["ok"]


@pytest.mark.parametrize(
    "mode,answer,expected",
    [
        ("exact", "我没查到小竹川公园，推荐去白鹭茶室。", False),
        ("fallback", "我没查到小竹川公园，推荐有快照可查的梅山公园。", True),
        ("fallback", "我没查到小竹川公园，快照有梅山公园，但不作为备选。", False),
        ("exact", "在本地攻略里查不到，不能说小竹川公园已经关门了。", True),
        ("exact", "小竹川公园查不到，但我确定没有这个地方。", False),
    ],
)
def test_qualification_does_not_cross_clauses(mode: str, answer: str, expected: bool) -> None:
    assert (
        grade(*pair(answer, alternate=mode == "fallback"), mode=mode, target=TARGET)["ok"]
        == expected
    )
