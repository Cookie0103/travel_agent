"""地区选城和按整批地点计算的地理提示，通过注册工具的入口验证。"""

from pathlib import Path
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.tools.search import SearchExecutor


@pytest.mark.asyncio
async def test_region_lookup_offers_sourced_cities_before_searching_places() -> None:
    def no_places() -> dict[str, list[dict[str, object]]]:
        raise AssertionError("选城市阶段不应搜索景点")

    tools = SearchExecutor(loader=no_places)
    for region in ("日本东北地区", "日本的东北地区", "東北地方", "Tohoku"):
        result = await tools.execute(
            RunContext(uuid4()), "search_region_cities", {"region": region}
        )
        assert result.code is None and result.data_mode == "snapshot" and not result.evidence_ids
        page = result.data["page"]
        assert isinstance(page, str) and all(
            f"**{city}**" in page for city in ("仙台", "盛冈", "青森")
        )
        assert "## 宫城县" in page and page.index("## 宫城县") < page.index("**仙台**")
        source = result.data["source_ref"]
        assert isinstance(source, str) and source.startswith("https://www.japan.travel/")
    for region in ("东京", "东北大学", "中国", "韩国东北地区"):
        result = await tools.execute(
            RunContext(uuid4()), "search_region_cities", {"region": region}
        )
        assert result.empty and not result.data


@pytest.mark.asyncio
async def test_city_search_keeps_all_candidates_in_order_and_identifies_both_close_pairs() -> None:
    places: list[dict[str, object]] = [
        {
            "city": "东京",
            "place_id": str(i),
            "name": f"景点{i}",
            "latitude": 35.7,
            "longitude": lon,
            "category": "park",
        }
        for i, lon in enumerate(
            (139.70, 139.81, 139.811, 139.701, 139.7001, 139.8101, 139.8111, 139.7011), 1
        )
    ]
    executor = SearchExecutor(loader=lambda: {"places": places, "articles": []})
    result = await executor.execute(
        RunContext(uuid4()), "search_places", {"city": "东京", "limit": 8, "recommend_count": 4}
    )
    assert result.code is None and result.data["places"] == places
    assert result.data["recommended_ranks"] == [1, 2, 3, 4]
    pairs = result.data["nearby_pairs"]
    assert isinstance(pairs, list)
    assert {(a, b) for a, b, meters in pairs if 0 < meters < 100} == {(1, 4), (2, 3)}
    one = await executor.execute(RunContext(uuid4()), "search_places", {"city": "东京", "limit": 1})
    assert "nearby_pairs" not in one.data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("region", "prefecture", "city"),
    [
        ("关东地区", "神奈川县", "横滨"),
        ("四国", "爱媛县", "松山"),
        ("関西地方", "大阪府", "大阪"),
    ],
)
async def test_region_pages_group_cities_under_prefectures(
    region: str, prefecture: str, city: str
) -> None:
    result = await SearchExecutor().execute(
        RunContext(uuid4()), "search_region_cities", {"region": region}
    )
    page = result.data["page"]
    assert isinstance(page, str) and f"## {prefecture}\n\n**{city}**" in page


def test_no_nearest_neighbor_for_a_duplicate_or_unknown_position() -> None:
    from backend.tools.contracts import ToolResult
    from backend.tools.search import place_suggestions

    row: dict[str, object] = {"place_id": "1", "latitude": 35.6, "longitude": 139.7}
    rows: list[dict[str, object]] = [row, row.copy(), {"place_id": "2"}]
    result = ToolResult({"places": rows})
    assert place_suggestions(result, rows, None) is result


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "expected"), [(2, [1, 2]), (8, [1, 2, 5, 6, 7, 8])])
async def test_default_shortlist_uses_provider_order_before_geography(
    count: int, expected: list[int]
) -> None:
    places: list[dict[str, object]] = [
        {"city": "东京", "place_id": key, "category": category, "latitude": 35.7, "longitude": lon}
        for key, category, lon in [
            ("a", "park", 139.70),
            ("b", "museum", 139.81),
            ("b", "museum", 139.81),
            ("h", "lodging", 139.70),
            ("c", "park", 139.811),
            ("d", "garden", 139.701),
            ("e", "temple", 139.72),
            ("f", "shrine", 139.73),
        ]
    ]
    executor = SearchExecutor(loader=lambda: {"places": places, "articles": []})
    result = await executor.execute(
        RunContext(uuid4()),
        "search_places",
        {
            "city": "东京",
            "limit": 8,
            "recommend_count": count,
        },
    )
    assert result.code is None and result.data["recommended_ranks"] == expected
    assert result.data["places"] == places


@pytest.mark.asyncio
async def test_unreadable_region_page_returns_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("backend.tools.region_wiki.WIKI", tmp_path)
    result = await SearchExecutor().execute(
        RunContext(uuid4()), "search_region_cities", {"region": "关东"}
    )
    assert result.code == "unavailable" and not result.evidence_ids
