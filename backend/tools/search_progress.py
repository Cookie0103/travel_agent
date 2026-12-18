"""隔离评测中单次运行的地点检索进度，随工具执行器释放。"""

import asyncio
from collections.abc import Callable
from dataclasses import replace

from pydantic import ValidationError

from backend.domain.catalog import PlaceSearchInput
from backend.domain.travel_request import city_key
from backend.tools.contracts import ToolResult

_GUIDANCE = (
    "地点查询配额已耗尽，快照连续未命中。停止换词重试，复用已有有效证据，"
    "如实标明资料缺口并先交付可核实的部分。未经用户授权不得替换地点，禁止编造。"
)


def _filters(search: PlaceSearchInput) -> tuple[str, str, bool | None]:
    # 与目录的硬过滤一致。返回数量和推荐数量不会使空结果变为非空。
    return city_key(search.city), search.category or "", search.indoor


class SearchProgress:
    def __init__(
        self, threshold: int, snapshot_hit: Callable[[PlaceSearchInput], bool] | None = None
    ) -> None:
        if type(threshold) is not int or threshold < 1:
            raise ValueError("连续空搜阈值必须是正整数")
        self._threshold = threshold
        self._snapshot_hit = snapshot_hit
        self._locks: dict[tuple[str, str, bool | None], asyncio.Lock] = {}
        self._misses = 0
        # 同一段内各组条件是否已经试过不指定关键词的宽查询。
        self._broad: dict[tuple[str, str, bool | None], bool] = {}

    def lock_for(self, arguments: dict[str, object]) -> asyncio.Lock | None:
        try:
            key = _filters(PlaceSearchInput.model_validate(arguments))
        except ValidationError:
            return None
        return self._locks.setdefault(key, asyncio.Lock())

    @property
    def stalled(self) -> bool:
        return self._misses >= self._threshold

    def skip(self, name: str, arguments: dict[str, object]) -> ToolResult | None:
        if not self.stalled or name != "search_places":
            return None
        try:
            search = PlaceSearchInput.model_validate(arguments)
        except ValidationError:
            return None  # 参数错误仍由原工具报告
        broad = self._broad.get(_filters(search))
        if broad is None or (not search.query and not broad):
            return None
        # 换词不会恢复在线额度，却可能从快照中找到用户指定的另一处地点。
        if self._snapshot_hit is not None and self._snapshot_hit(search):
            return None
        return ToolResult(
            {},
            code="blocked",
            detail=("repeat_blocked", "quota_empty_skipped"),
            data_mode="snapshot",
            suggestion=_GUIDANCE,
        )

    def observe(self, name: str, result: ToolResult, arguments: dict[str, object]) -> ToolResult:
        if name == "load_skill" or (name == "search_places" and "repeat_blocked" in result.detail):
            return result
        if (
            name != "search_places"
            or result.code is not None
            or not result.empty
            or result.evidence_ids
            or result.data.get("places")
            or result.external is None
            or result.external.kind != "quota_exhausted"
        ):
            self._misses = 0
            self._broad.clear()
            return result
        search = PlaceSearchInput.model_validate(arguments)
        key = _filters(search)
        self._broad[key] = not search.query or self._broad.get(key, False)
        self._misses += 1
        if not self.stalled:
            return result
        return replace(
            result,
            code="blocked",
            detail=("repeat_blocked", "quota_empty_executed"),
            suggestion=_GUIDANCE,
        )
