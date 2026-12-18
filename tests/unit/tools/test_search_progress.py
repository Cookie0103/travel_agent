from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from backend.domain.catalog import Place, PlaceSearchInput, search
from backend.domain.execution import RunContext
from backend.domain.external_data import ExternalAttempt
from backend.services import catalog
from backend.services.travel import TravelService
from backend.tools.contracts import ToolResult
from backend.tools.search_progress import SearchProgress
from data.import_catalog import load_snapshot

PLACES = "search_places"
ARGS: dict[str, object] = {"city": "京都", "query": "庭园", "category": "garden", "indoor": False}
MISS = ToolResult(
    {"places": []},
    empty=True,
    data_mode="snapshot",
    external=ExternalAttempt(kind="quota_exhausted", cap_scope="daily"),
    warnings=("快照",),
    external_skill_needed=True,
)


def test_threshold_counts_consecutive_empty_quota_results_without_losing_metadata() -> None:
    progress = SearchProgress(2)
    assert progress.observe(PLACES, MISS, ARGS) is MISS
    skill = ToolResult({"already_loaded": True})
    assert progress.observe("load_skill", skill, {}) is skill
    assert not progress.stalled and progress.skip(PLACES, ARGS) is None
    for city in ("京都", "东京"):
        blocked = progress.observe(PLACES, MISS, ARGS | {"city": city})
        assert progress.stalled and blocked.code == "blocked"
        assert blocked.detail == ("repeat_blocked", "quota_empty_executed")
        assert all(
            word in blocked.suggestion for word in ("有效证据", "缺口", "先交付", "授权", "编造")
        )
        assert replace(blocked, code=None, detail=(), suggestion="") == MISS
    assert not SearchProgress(2).stalled


def test_skip_only_spent_filters_and_allow_one_broader_lookup() -> None:
    progress = SearchProgress(1)
    progress.observe(PLACES, MISS, ARGS)
    for change in (
        {"city": "大阪"},
        {"category": "park"},
        {"indoor": True},
        {"indoor": None},
        {"query": "  "},
        {"limit": 0},
    ):
        assert progress.skip(PLACES, ARGS | change) is None
    assert progress.skip("search_content", ARGS) is None
    retry = ARGS | {"city": " 京都市 ", "limit": 8, "query": "日式园林", "recommend_count": 2}
    blocked = progress.skip(PLACES, retry)
    assert blocked and blocked.code == "blocked" and blocked.external is None
    assert blocked.detail == ("repeat_blocked", "quota_empty_skipped")
    assert progress.observe(PLACES, blocked, retry) is blocked
    assert progress.stalled
    broad = {k: v for k, v in ARGS.items() if k != "query"}
    assert progress.skip(PLACES, broad) is None
    progress.observe(PLACES, MISS, broad)
    assert progress.skip(PLACES, ARGS) and progress.skip(PLACES, broad | {"query": ""})


@pytest.mark.parametrize(
    ("name", "result"),
    [
        ("search_content", MISS),
        ("get_saved_plan", ToolResult({})),
        (PLACES, replace(MISS, data_mode="live", external=ExternalAttempt(attempts=1))),
        (PLACES, replace(MISS, external=None)),
        (PLACES, replace(MISS, external=ExternalAttempt(kind="timeout"))),
        (PLACES, replace(MISS, code="unavailable")),
        (PLACES, replace(MISS, empty=False, data={"places": [{"name": "庭园"}]})),
        (PLACES, replace(MISS, evidence_ids=("new",))),
    ],
)
def test_new_evidence_other_tools_and_nonquota_empties_reset_the_streak(
    name: str, result: ToolResult
) -> None:
    progress = SearchProgress(2)
    for _ in range(2):
        progress.observe(PLACES, MISS, ARGS)
    assert progress.stalled
    assert progress.observe(name, result, ARGS) is result
    assert not progress.stalled and progress.skip(PLACES, ARGS) is None
    assert progress.observe(PLACES, MISS, ARGS) is MISS


@pytest.mark.parametrize("threshold", [0, -1, True])
def test_invalid_threshold_cannot_block_an_initial_search(threshold: int) -> None:
    with pytest.raises(ValueError):
        SearchProgress(threshold)


def test_empty_keyword_already_covered_the_snapshot_for_that_city_and_filter() -> None:
    progress = SearchProgress(2)
    broad: dict[str, object] = {"city": "大阪"}
    progress.observe(PLACES, MISS, broad)
    progress.observe(PLACES, MISS, ARGS)
    assert progress.skip(PLACES, broad) is not None
    assert progress.skip(PLACES, broad | {"query": "公园"}) is not None
    assert progress.skip(PLACES, broad | {"category": "park"}) is None
    found = ToolResult({"places": [{"name": "公园"}]}, data_mode="snapshot", evidence_ids=("p",))
    assert progress.observe(PLACES, found, broad | {"category": "park"}) is found
    assert progress.skip(PLACES, broad) is None


@pytest.mark.asyncio
async def test_verified_local_snapshot_keeps_hits_and_refreshes_expired_or_replaced_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    places = [p.model_dump(mode="json") for p in load_snapshot() if isinstance(p, Place)]
    assert places
    key = "test-" + str(uuid4())
    data = {"places": places, "articles": []}
    travel = Mock(spec=TravelService)
    travel.database = Mock()
    travel.database.engine.url.render_as_string.return_value = key
    service = catalog.CatalogService(travel)
    probe = SearchProgress(5, service.snapshot_hit)
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(catalog, "monotonic", clock)
    monkeypatch.setitem(catalog._CACHE, key, ((len(places), 1), data))
    monkeypatch.setattr(service, "_catalog", AsyncMock(return_value=data))
    missing: dict[str, object] = {"city": "京都", "query": "不存在的测试地点"}
    for i in range(5):
        probe.observe(PLACES, MISS, missing | {"query": f"未命中{i}"})
    # 其他执行器的缓存不替代本轮目录核验。
    assert probe.skip(PLACES, missing) is None
    await service._load(RunContext(uuid4()))
    assert all(probe.skip(PLACES, missing | {"query": f"未命中{i}"}) for i in range(5, 199))
    for p in places:
        for term in (p["name"], p["category"]):
            assert probe.skip(PLACES, {"city": "京都市", "query": term}) is None
        for alias in p["aliases"]:
            # 快照的别名可能含零宽字符。以实际目录能否命中为准，避免两套匹配规则。
            args = PlaceSearchInput(city="京都市", query=alias)
            assert (probe.skip(PLACES, args.model_dump()) is None) == bool(search(places, args))
    assert not service.snapshot_hit(PlaceSearchInput(city="无覆盖的测试城"))
    assert not service.snapshot_hit(PlaceSearchInput(city="京都", category="no_such_category"))
    assert probe.skip(PLACES, missing)
    clock.return_value += 60
    assert probe.skip(PLACES, missing) is None
    await service._load(RunContext(uuid4()))
    assert probe.skip(PLACES, missing)
    monkeypatch.setitem(catalog._CACHE, key, ((len(places), 2), {"places": places, "articles": []}))
    assert probe.skip(PLACES, missing) is None
