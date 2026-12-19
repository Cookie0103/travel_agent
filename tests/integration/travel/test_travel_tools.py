"""R01/R03/R15/R16：真实数据库旅行工具的参数、归属、串行与受控Skill边界。"""

import asyncio
import json
from typing import get_args
from uuid import UUID, uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.tool_facts import SkillName
from backend.domain.travel_request import RequestPatch
from backend.persistence.catalog import import_catalog
from backend.services.common import transaction
from backend.services.travel import TravelService
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import DEFINITIONS, SCHEMAS, SKILL_TOPICS, TravelToolExecutor
from data.import_catalog import load_snapshot
from tests.integration.user_turn import start_turn

pytestmark = pytest.mark.integration


def test_catalog_tools_return_snapshot_with_owned_evidence(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """R03/R05：快照结果与证据配对，不能沿用fixture标签或接受伪造地点ID。"""
    runner, service, context = travel_setup

    async def exercise() -> None:
        async with transaction(service.database) as db:
            await import_catalog(db, load_snapshot())
        executor = TravelToolExecutor(service)
        result = await executor.execute(
            context, "search_places", {"city": "京都", "query": "清水寺", "limit": 1}
        )
        assert result.code is None and result.data_mode == "snapshot" and not result.empty
        records = await service.resolve_evidence(
            context, [UUID(key) for key in result.evidence_ids]
        )
        assert len(records) == 1 and records[0].status == "verified"
        facts = await executor.execute(
            context, "get_place_facts", {"entity_id": records[0].entity_id}
        )
        assert facts.code is None and facts.evidence_ids
        missing = await executor.execute(context, "get_place_facts", {"entity_id": "fake"})
        assert missing.code == "blocked"
        osaka = await executor.execute(context, "search_content", {"city": "大阪", "limit": 1})
        assert osaka.code is None and not osaka.empty and len(osaka.evidence_ids) == 1
        assert [row["city"] for row in json.loads(json.dumps(osaka.data))["articles"]] == ["大阪"]
        empty = await executor.execute(context, "search_content", {"city": "仙台"})
        assert empty.empty and empty.code is None and empty.data_mode == "snapshot"

    runner.run(exercise())


def test_every_listed_skill_can_be_read_and_is_deduplicated(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, service, context = travel_setup

    async def exercise() -> None:
        executor = TravelToolExecutor(service, max_calls=None)
        loader = next(tool for tool in DEFINITIONS if tool.name == "load_skill")
        assert set(SKILL_TOPICS) == set(get_args(SkillName))
        for name, topic in SKILL_TOPICS.items():
            assert f"{name}：{topic}" in loader.description
            result = await executor.execute(context, "load_skill", {"name": name})
            assert result.code is None
            body = SkillConfig().path(name).read_text(encoding="utf-8")
            assert result.data["instructions"] == body
            repeat = await executor.execute(context, "load_skill", {"name": name})
            assert repeat.data == {"name": name, "already_loaded": True}

    runner.run(exercise())


def test_wiki_then_confirmed_city_reuses_request_and_queries_only_that_city(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, service, context = travel_setup

    async def exercise() -> None:
        async with transaction(service.database) as db:
            await import_catalog(db, load_snapshot())
        initial = await service.read_request(context)
        await service.patch_request(
            context, RequestPatch(expected_revision=initial.revision, clear=("city",))
        )
        before = await service.read_request(context)
        assert before.city is None
        ask = await start_turn(service, context, "这次考虑去关西地区。")
        wiki = await TravelToolExecutor(service).execute(
            ask, "search_region_cities", {"region": "关西地区"}
        )
        assert wiki.code is None and wiki.data_mode == "snapshot" and not wiki.evidence_ids
        assert "京都府" in str(wiki.data["page"]) and await service.read_request(ask) == before

        chosen = await start_turn(service, context, "我选京都，其他条件照旧。")
        tools = TravelToolExecutor(service)
        update = await tools.execute(
            chosen,
            "update_travel_request",
            {
                "expected_revision": before.revision,
                "set": {"city": "京都"},
                "explicit_fields": ["city"],
            },
        )
        assert update.code is None
        after = await service.read_request(chosen)
        assert (after.city, after.adults, after.start_date, after.end_date) == (
            "京都",
            before.adults,
            before.start_date,
            before.end_date,
        )
        result = await tools.execute(
            chosen, "search_places", {"city": after.city, "limit": 8, "recommend_count": 2}
        )
        assert result.code is None and result.evidence_ids
        places = result.data["places"]
        ranks = result.data["recommended_ranks"]
        assert isinstance(places, list) and isinstance(ranks, list) and len(ranks) == 2
        assert all(places[rank - 1]["city"] == "京都" for rank in ranks)

    runner.run(exercise())


def test_tool_arguments_and_registry_cannot_grant_write_permissions(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """R01/R15/R16：参数不能注入身份或权限；文本声称确认也没有正式写工具。"""
    runner, service, context = travel_setup

    async def exercise() -> None:
        assert {d.name for d in DEFINITIONS} == SCHEMAS.keys()
        assert all(d.schema == SCHEMAS[d.name].model_json_schema() for d in DEFINITIONS)
        executor = TravelToolExecutor(service)
        forbidden = await executor.execute(context, "confirm_booking", {"confirmed": True})
        assert forbidden.code == "blocked"
        injected = await executor.execute(
            context, "search_places", {"city": "京都", "user_id": str(uuid4())}
        )
        assert injected.code == "validation"
        escaped = await executor.execute(context, "load_skill", {"name": "../../.env"})
        assert escaped.code == "validation"
        skill = await executor.execute(context, "load_skill", {"name": "hotel-comparison"})
        again = await executor.execute(context, "load_skill", {"name": "hotel-comparison"})
        assert "instructions" in skill.data and again.data["already_loaded"] is True
        assert "instructions" not in again.data
        other_run = await executor.execute(
            RunContext(context.user_id, context.session_id),
            "load_skill",
            {"name": "hotel-comparison"},
        )
        assert other_run.code == "blocked"

    runner.run(exercise())


def test_maximum_catalog_search_is_bounded_and_details_remain_complete(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """实际dev寺/limit8曾整条blocked；搜索摘要不丢ID/来源，PG完整事实可再读取。"""
    runner, travel, context = travel_setup

    async def exercise() -> None:
        async with transaction(travel.database) as db:
            await import_catalog(db, load_snapshot())
        executor = TravelToolExecutor(travel)
        for name, query, collection, detail, identity in (
            ("search_places", "寺", "places", "get_place_facts", "place_id"),
            ("search_content", "", "articles", "get_article", "article_id"),
        ):
            result = await executor.execute(
                context,
                name,
                {
                    "city": "京都",
                    "query": query,
                    "limit": 8,
                    **({"recommend_count": 2} if name == "search_places" else {}),
                },
            )
            assert result.code is None and not result.empty
            rows = result.data[collection]
            assert isinstance(rows, list) and len(rows) == 8
            assert len(result.evidence_ids) == 8
            if name == "search_places":
                assert result.data.get("nearby_pairs")
                # 固定京都快照中第1、3项为未知类别，第4项是 information。
                assert [row["category"] for row in rows[:5]] == [
                    "unknown",
                    "museum",
                    "unknown",
                    "information",
                    "boundary_stone",
                ]
                assert result.data["recommended_ranks"] == [2, 5]
                assert all("latitude" in row and "longitude" in row for row in rows)
            assert all(row["source"]["source_ref"] and row["evidence_id"] for row in rows)
            assert all("field_sources" not in row for row in rows)
            mistaken = await executor.execute(
                context, detail, {"entity_id": rows[0]["evidence_id"]}
            )
            assert mistaken.code == "blocked" and mistaken.empty is False
            complete = await executor.execute(context, detail, {"entity_id": rows[0][identity]})
            assert complete.code is None
            records = await travel.resolve_evidence(context, [UUID(complete.evidence_ids[0])])
            value = records[0].value
            assert isinstance(value, dict)
            details = complete.data[collection]
            assert isinstance(details, list)
            assert details[0]["source"] == value["source"]
            if collection == "places":
                assert "field_sources" in details[0]
                assert rows[0]["coordinate_kind"] == value["coordinate_kind"]
            else:
                assert details[0]["text"] == value["text"]

    runner.run(exercise())


def test_tool_calls_are_serialized_and_failures_count_toward_limit(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """R01/R04：同轮写操作排他；并行提出的同revision更新不能交错覆盖。"""
    runner, service, context = travel_setup
    context = runner.run(start_turn(service, context, "3个人或者4个人"))

    async def exercise() -> None:
        executor = TravelToolExecutor(service, max_calls=3)
        results = await asyncio.gather(
            *(
                executor.execute(
                    context,
                    "update_travel_request",
                    {
                        "expected_revision": 1,
                        "set": {"adults": adults},
                        "explicit_fields": ["adults"],
                    },
                )
                for adults in (3, 4)
            )
        )
        assert sum(r.code is None for r in results) == 1
        assert sum(r.code == "conflict" for r in results) == 1
        invalid = await executor.execute(context, "search_places", {})
        assert invalid.code == "validation"
        exhausted = await executor.execute(context, "load_skill", {"name": "hotel-comparison"})
        assert exhausted.code == "blocked" and executor.calls == 3

    runner.run(exercise())


def test_naive_route_time_has_safe_repair_feedback_without_input_echo(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """R06：缺时区必须拒绝并可修复，不能回显私有时间或原异常。"""
    runner, service, context = travel_setup

    async def exercise() -> None:
        executor = TravelToolExecutor(service)
        result = await executor.execute(
            context,
            "estimate_routes",
            {
                "expected_revision": 1,
                "legs": [
                    {
                        "from_evidence_id": str(uuid4()),
                        "to_evidence_id": str(uuid4()),
                        "departure": "2026-11-03T10:11:12",
                    }
                ],
            },
        )
        assert result.code == "validation"
        assert "+09:00" in result.suggestion and "时区" in result.suggestion
        assert "10:11:12" not in result.suggestion
        assert executor.calls == 1
        schema = SCHEMAS["estimate_routes"].model_json_schema()
        assert "+09:00" in str(schema)

    runner.run(exercise())


def test_human_tools_and_routes_exceed_old_run_limits(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    """R15：人工次数取消仍保留真实 PG 每日计数，不清账本。"""
    from backend.adapters.external_api import ApiUsage
    from backend.profile import HUMAN

    runner, travel, context = travel_setup

    async def exercise() -> None:
        usage = ApiUsage(travel.database, {"TRAVEL_PROFILE": "human"})
        executor = TravelToolExecutor(
            travel, max_calls=HUMAN.max_calls, max_validations=HUMAN.max_validations
        )
        for _ in range(85):
            await usage.consume("routes")
            result = await executor.execute(context, "load_skill", {"name": "hotel-comparison"})
            assert result.code is None
        assert usage.used["routes"] == executor.calls == 85
        assert usage.daily["routes"] == 600

    runner.run(exercise())


def test_exhausted_places_distinguishes_absent_snapshot_from_missed_keyword(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from backend.adapters.external_api import CALL_OBSERVATIONS
    from backend.domain.catalog import PlaceSearchInput
    from backend.domain.external_data import ExternalAttempt, ExternalDataError
    from backend.tools.fencing import fence_payload

    runner, service, context = travel_setup
    calls = 0

    async def refuse(*_: object) -> None:
        nonlocal calls
        calls += 1
        observations = CALL_OBSERVATIONS.get()
        assert observations is not None
        quota = ExternalAttempt(kind="quota_exhausted", cap_scope="daily")
        # 地理编码重试已恢复，随后的地点查询无配额。
        observations.extend([ExternalAttempt(recovered_from="timeout", attempts=2), quota])
        raise ExternalDataError("额度耗尽", info=quota)

    async def exercise() -> None:
        async with transaction(service.database) as db:
            await import_catalog(db, load_snapshot())
        monkeypatch.setattr(
            service,
            "live",
            SimpleNamespace(
                google=SimpleNamespace(search_places=refuse), data_mode="live", evidence={}
            ),
        )
        executor = TravelToolExecutor(service)
        args = PlaceSearchInput(
            city="京都", query="无匹配关键词", category="museum", limit=2, recommend_count=1
        )
        missed = await executor.execute(context, "search_places", args.model_dump())
        assert not missed.evidence_ids and missed.empty and "recovery" not in missed.data
        assert any("省略关键词" in warning for warning in missed.warnings)
        data = fence_payload(missed.model_payload(), "search_places")["data"]
        assert isinstance(data, dict)
        assert data["recovery"] == {"op": "omit_query", "requires_user_approval": True}
        assert missed.external and missed.external.kind == "quota_exhausted"
        assert missed.data_mode == "snapshot"
        absent = await executor.execute(
            context, "search_places", {**args.model_dump(), "category": "无该类别"}
        )
        assert not absent.evidence_ids and absent.empty
        assert any("换关键词" in w for w in absent.warnings)
        gap = fence_payload(absent.model_payload(), "search_places")["data"]
        assert isinstance(gap, dict) and gap["recovery"] == {"op": "report_gap"}
        assert calls == 2
        # 用户另行允许备选，模型沿用其余参数。只有真正查到的备选可发布证据。
        retry = await executor.execute(context, "search_places", args.model_dump(exclude={"query"}))
        assert retry.data_mode == "snapshot" and len(retry.evidence_ids) == 2
        assert retry.external and retry.external.kind == "quota_exhausted"
        assert "recovery" not in str(retry.model_payload()["data"])
        records = await service.resolve_evidence(context, [UUID(key) for key in retry.evidence_ids])
        assert len(records) == 2 and all(r.data_mode == "snapshot" for r in records)

    runner.run(exercise())
