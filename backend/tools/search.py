"""旅行查询工具的共享定义、地区目录查询和离线景点检索。"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from pydantic import ValidationError

from backend.domain.catalog import (
    SIGHTSEEING_CATEGORIES,
    ContentSearchInput,
    PlaceSearchInput,
    search,
)
from backend.domain.execution import RunContext
from backend.domain.geo import haversine_m
from backend.tools.contracts import RESULT_LIMIT, ToolDefinition, ToolResult
from backend.tools.region_wiki import RegionSearchInput, region_result

__all__ = ["ContentSearchInput", "PlaceSearchInput", "search", "SearchExecutor", "DEFINITIONS"]

DEFINITIONS = (
    ToolDefinition(
        "search_places",
        "查询景点属性与来源，营业时间缺失时为未知。本次要求优先；已确认兴趣可用作主题，点名查询保留原词。无主题时query用空字符串，城市只填city；优先一次limit=8取候选，有够用证据就规划，不逐景点重复搜索。",
        PlaceSearchInput.model_json_schema(),
    ),
    ToolDefinition(
        "search_region_cities",
        "读取旅行 Wiki 的地区页（都道府县、城市、特色和来源），供用户选择。",
        RegionSearchInput.model_json_schema(),
    ),
    ToolDefinition(
        "search_content",
        "查询攻略段落及引用；测试数据不能当实时事实。",
        ContentSearchInput.model_json_schema(),
    ),
)
FIXTURE = Path(__file__).resolve().parents[2] / "data" / "fixtures" / "kyoto.json"


def load_fixture(path: Path = FIXTURE) -> dict[str, list[dict[str, object]]]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("测试数据格式错误")
    result: dict[str, list[dict[str, object]]] = {}
    for key in ("places", "articles"):
        rows = value.get(key)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("测试数据缺少集合")
        result[key] = [{str(k): v for k, v in row.items()} for row in rows]
    return result


def place_suggestions(
    result: ToolResult, rows: list[dict[str, object]], recommend_count: int | None
) -> ToolResult:
    """推荐沿用来源顺序。另列原始行号与最近邻直线距离，仅供入选后分天。"""
    candidate_ranks = list(range(1, len(rows) + 1))
    if recommend_count is not None:
        ranks: dict[str, int] = {}
        for rank, row in enumerate(rows, 1):
            place_id = row.get("place_id")
            if (
                isinstance(place_id, str)
                and str(row.get("category")).strip().casefold() in SIGHTSEEING_CATEGORIES
            ):
                ranks.setdefault(place_id, rank)
        candidate_ranks = list(ranks.values())[:recommend_count]
        result = replace(result, data={**result.data, "recommended_ranks": candidate_ranks})
    points: dict[str, tuple[int, float, float]] = {}
    for rank in candidate_ranks:
        row = rows[rank - 1]
        place, lat, lon = row.get("place_id"), row.get("latitude"), row.get("longitude")
        if (
            isinstance(place, str)
            and isinstance(lat, (float, int))
            and isinstance(lon, (float, int))
        ):
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                points.setdefault(place, (rank, lat, lon))
    pairs = set()
    if len(points) > 1:
        for rank, lat, lon in points.values():
            distance, other = min(
                (haversine_m(lat, lon, y, x), index)
                for index, y, x in points.values()
                if index != rank
            )
            pairs.add((min(rank, other), max(rank, other), round(distance)))
    if pairs:
        enriched = replace(result, data={**result.data, "nearby_pairs": sorted(pairs)})
        if len(json.dumps(enriched.payload(), ensure_ascii=False, default=str)) <= RESULT_LIMIT:
            return enriched
    return result


class SearchExecutor:
    """固定只读注册表；API/MCP/离线演示共用参数验证和错误语义。"""

    def __init__(
        self,
        loader: Callable[[], dict[str, list[dict[str, object]]]] = load_fixture,
        *,
        timeout_seconds: float = 5,
        max_calls: int = 12,
    ) -> None:
        self.loader, self.timeout_seconds, self.max_calls = loader, timeout_seconds, max_calls
        self.definitions = {d.name: d for d in DEFINITIONS}
        self.calls = 0

    async def execute(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolResult:
        if name not in self.definitions:
            return ToolResult({}, code="blocked", suggestion="请选择已注册的旅行工具")
        definition = self.definitions[name]
        try:
            parsed: ContentSearchInput | RegionSearchInput
            if name == "search_region_cities":
                parsed = RegionSearchInput.model_validate(arguments)
            else:
                input_type = PlaceSearchInput if name == "search_places" else ContentSearchInput
                parsed = input_type.model_validate(arguments)
        except ValidationError:
            return ToolResult(
                {}, code="validation", suggestion="检查城市、筛选条件和 limit；不接受身份参数"
            )
        if self.calls >= self.max_calls:
            return ToolResult({}, code="blocked", suggestion="本轮工具次数已达上限")
        self.calls += 1
        if isinstance(parsed, RegionSearchInput):
            return region_result(parsed)
        collection = "places" if isinstance(parsed, PlaceSearchInput) else "articles"
        try:
            async with asyncio.timeout(min(self.timeout_seconds, definition.timeout_seconds)):
                data = await asyncio.to_thread(self.loader)
                rows = search(data[collection], parsed)
        except TimeoutError:
            return ToolResult({}, code="timeout", suggestion="稍后重试数据查询")
        except (OSError, ValueError, KeyError):
            return ToolResult({}, code="unavailable", suggestion="检查本地数据文件")
        if len(json.dumps(rows, ensure_ascii=False)) > definition.max_result_chars:
            return ToolResult({}, code="blocked", suggestion="缩小查询范围")
        result = ToolResult(
            {collection: rows}, empty=not rows, warnings=("人工测试数据，非实时事实；营业时间未知",)
        )
        return (
            place_suggestions(result, rows, parsed.recommend_count)
            if isinstance(parsed, PlaceSearchInput)
            else result
        )
