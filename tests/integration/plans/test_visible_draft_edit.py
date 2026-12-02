"""公开开发回归：真实展示事件、数据库行与地点证据独立验收首次保存前的局部修改。"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from backend.domain.catalog import Place
from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal, RouteEstimate, RouteInput
from backend.domain.plans import InitialStage, PlanDraft, StageInput
from backend.domain.travel_request import RequestPatch
from backend.persistence.models import EvidenceRow, PlanDraftRow, PlanRow
from backend.providers.routes_fixture import RouteRate
from backend.services.common import ServiceError, transaction
from backend.services.planning import PlanningService
from backend.services.plans import DraftLockInput, PlanService
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from tests.integration.plans.test_plans import version_count
from tests.integration.travel.test_travel import isolated_travel_setup as isolated_travel_setup
from tests.integration.travel.test_travel import travel_setup as travel_setup
from tests.integration.user_turn import start_turn
from tests.unit.domain.test_itinerary import item, place, record

pytestmark = pytest.mark.integration
EDIT = "把第二天下午的公园换成室内活动，六点那家餐厅别动，先给我看看"


@pytest.mark.parametrize(
    "scenario",
    ["ok", "too_far", "ambiguous", "outdoor", "no_indoor_source", "unknown_route", "closed"],
)
def test_edit_preview_in_postgres(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    runner, travel, context = travel_setup
    # 模拟 CI 收集测试后先运行其它模块；新创建的证据应从本次操作起计时。
    monkeypatch.setattr(
        "tests.unit.domain.test_itinerary.NOW", datetime.now(UTC) - timedelta(minutes=10)
    )

    async def exercise() -> None:
        request = (
            await travel.patch_request(
                context,
                RequestPatch.model_validate({"expected_revision": 1, "set": {"transport": "walk"}}),
            )
        ).request
        entities = [
            ("first", "attraction"),
            ("morning", "park" if scenario == "ambiguous" else "attraction"),
            ("old", "park"),
            ("dinner", "restaurant"),
            ("new", "park" if scenario == "outdoor" else "museum"),
        ]
        now = datetime.now(UTC)
        facts = [
            record(
                place().model_copy(
                    update={
                        "name": name,
                        "place_id": "fixture:" + name,
                        "category": category,
                        "indoor": category == "museum",
                        "opening_hours": "Mo-Su 09:00-12:00"
                        if name == "new" and scenario == "closed"
                        else "24/7",
                        "field_sources": {
                            **(
                                {}
                                if name == "new" and scenario == "no_indoor_source"
                                else {"indoor": "fixture:venue-survey"}
                            ),
                            "opening_hours": "fixture:venue-survey",
                        },
                    }
                ),
                request,
                now=now,
            )
            for name, category in entities
        ]
        await travel.record_evidence(context, facts)
        rates = tuple(
            RouteRate(
                endpoints=(a.entity_id, b.entity_id),
                transport="walk",
                minutes=120 if scenario == "too_far" and a == facts[4] else 10,
                fare_per_person=Decimal(0),
            )
            for a, b in [
                (facts[0], facts[1]),
                (facts[1], facts[2]),
                (facts[2], facts[3]),
                (facts[1], facts[4]),
                (facts[4], facts[3]),
            ]
        )
        if scenario == "unknown_route":
            rates = tuple(r for r in rates if facts[4].entity_id not in r.endpoints)
        monkeypatch.setattr("backend.services.planning.load_routes", lambda: (rates, "fixture"))

        def hour(h: int) -> str:
            return f"2026-11-04T{h:02}:00+09:00"

        schedule = [(9, 10), (12, 13), (15, 17), (18, 19)]
        items = [item(f, hour(s), hour(e)) for f, (s, e) in zip(facts[:4], schedule, strict=True)]
        routes = await PlanningService(travel).routes(
            context,
            RouteInput.model_validate(
                {
                    "expected_revision": request.revision,
                    "legs": [
                        {
                            "from_evidence_id": a.place_evidence_id,
                            "to_evidence_id": b.place_evidence_id,
                            "departure": a.end,
                        }
                        for a, b in pairwise(items)
                    ],
                }
            ),
        )
        for index, route in enumerate(routes, 1):
            items[index] = items[index].model_copy(update={"route_evidence_id": route.evidence_id})
        service = PlanService(travel)
        before = await service.stage(
            context,
            StageInput(
                change=InitialStage(
                    kind="initial",
                    proposal=ItineraryProposal(
                        expected_revision=request.revision, items=tuple(items)
                    ),
                )
            ),
        )
        assert before.validation.status != "conflict"
        target = before.content.items[2]
        edit = await start_turn(travel, context, EDIT)
        args: dict[str, object] = {
            "change": {
                "kind": "replace_draft_item",
                "draft_id": str(before.draft_id),
                "expected_revision": request.revision,
                "base_version": 0,
                "item_id": str(target.item_id),
                "place_evidence_id": str(facts[4].evidence_id),
            }
        }
        tool = TravelToolExecutor(travel)
        result = await tool.execute(edit, "stage_plan_change", args)
        if scenario in {"ambiguous", "outdoor", "no_indoor_source"}:
            assert (
                result.code and ("哪" if scenario == "ambiguous" else "室内") in result.suggestion
            )
            return
        assert result.code is None, result.suggestion
        after_id = UUID(str(result.data["draft_id"]))
        assert after_id != before.draft_id
        async with transaction(travel.database) as db:
            row = await db.get(PlanDraftRow, after_id)
            assert row is not None
            after = PlanDraft.model_validate(row.payload)
            parent = await db.get(PlanRow, after.plan_id)
            assert parent and parent.current_version == 0 and before.plan_id == parent.id
        assert after.content.items[:2] == before.content.items[:2]
        assert after.content.items[2].place_evidence_id == facts[4].evidence_id
        assert after.content.items[3].place_evidence_id == facts[3].evidence_id
        assert after.content.items[3].start == items[3].start
        view = await service.get_draft(context.user_id, after_id)
        cards = view["cards"]
        assert isinstance(cards, list)
        inbound = cards[3].get("inbound_route")
        assert isinstance(inbound, dict)
        if scenario == "unknown_route":
            assert inbound["minutes"] is None and inbound["margin_minutes"] is None
        else:
            assert inbound["minutes"] == (120 if scenario == "too_far" else 10)
            assert inbound["margin_minutes"] == (-60 if scenario == "too_far" else 50)
            assert inbound["source_ref"]
        if scenario in {"too_far", "closed"}:
            code = "route_gap" if scenario == "too_far" else "opening_hours"
            assert any(c.code == code and c.status == "conflict" for c in after.validation.checks)
            with pytest.raises(ServiceError):
                await service.confirm(context.user_id, after_id)
            return
        assert any(
            c.code == "opening_hours" and c.subject == "item:2" and c.status == "verified"
            for c in after.validation.checks
        )
        replay = await service.stage(edit, StageInput.model_validate(args))
        assert replay.draft_id == after_id
        if scenario == "ok":
            other_turn = await start_turn(travel, context, "把第二天的晚餐换成另一家")
            with pytest.raises(ServiceError, match="草稿"):
                await service.stage(other_turn, StageInput.model_validate(args))
        with pytest.raises(ServiceError, match="草稿"):
            await service.confirm(context.user_id, before.draft_id)
        saved = await service.confirm(context.user_id, after_id)
        assert saved.version == 1 and saved.content == after.content

    runner.run(exercise())


@pytest.mark.parametrize("wrong_district", [False, True])
def test_shanghai_chat_replacement_delivery(
    isolated_travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    wrong_district: bool,
) -> None:
    from backend.persistence.catalog import import_catalog
    from backend.services.runs import MessageInput, RunService, RunView
    from data.shanghai_demo import places

    runner, travel, context = isolated_travel_setup

    async def exercise() -> None:
        async with transaction(travel.database) as db:
            await import_catalog(db, places())
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {
                    "expected_revision": 1,
                    "set": {
                        "city": "上海",
                        "transport": "walk",
                        "start_date": "2026-12-10",
                        "end_date": "2026-12-11",
                        "day_districts": [
                            {
                                "date": "2026-12-10",
                                "district": "静安",
                                "source_quote": "第一天去静安",
                            },
                            {
                                "date": "2026-12-11",
                                "district": "黄浦",
                                "source_quote": "第二天去黄浦",
                            },
                        ],
                    },
                }
            ),
        )
        runs = RunService(travel.database)

        async def chat(text: str, visible: UUID | None = None) -> RunView:
            posted = await runs.submit(
                context.user_id,
                context.session_id,
                MessageInput(client_message_id=uuid4(), text=text, visible_draft_id=visible),
            )
            await asyncio.gather(*tuple(runs.tasks.values()))
            return await runs.get(context.user_id, posted.run_id)

        first = await chat("演示：上海公园与晚餐")
        assert first.presentations, first.answer
        assert first.business_result
        source_id = first.business_result.draft_id
        assert source_id
        if wrong_district:
            from backend.services.catalog import CatalogService

            async with transaction(travel.database) as db:
                source_row = await db.get(PlanDraftRow, source_id)
                assert source_row
                source = PlanDraft.model_validate(source_row.payload)
            wrong = (
                await CatalogService(travel).get(
                    context, "places", "synthetic:shanghai/jingan-gallery"
                )
            ).evidence[0]
            bad = await PlanService(travel).stage(
                await start_turn(travel, context, EDIT),
                StageInput.model_validate(
                    {
                        "change": {
                            "kind": "replace_draft_item",
                            "draft_id": source_id,
                            "base_version": 0,
                            "expected_revision": source.request_revision,
                            "item_id": source.content.items[2].item_id,
                            "place_evidence_id": wrong.evidence_id,
                        }
                    }
                ),
            )
            assert any(
                c.code == "day_district" and c.status == "conflict" for c in bad.validation.checks
            )
            with pytest.raises(ServiceError):
                await PlanService(travel).confirm(context.user_id, bad.draft_id)
            await runs.close()
            return
        revised = await chat(EDIT, source_id)
        assert revised.presentations, revised.answer
        assert (
            revised.business_result
            and revised.business_result.draft_id
            and revised.business_result.draft_id != source_id
        )
        async with transaction(travel.database) as db:
            from backend.persistence import runs as repository

            before_row = await db.get(PlanDraftRow, source_id)
            after_row = await db.get(PlanDraftRow, revised.business_result.draft_id)
            assert before_row and after_row
            before, after = (PlanDraft.model_validate(r.payload) for r in (before_row, after_row))
            row = await db.get(PlanRow, before.plan_id)
            assert row and row.current_version == 0
            shown = []
            for event in await repository.presentations(db, revised.run_id):
                presentation = event.get("presentation")
                data = presentation.get("data") if isinstance(presentation, dict) else None
                if isinstance(data, dict) and isinstance(data.get("draft_id"), str):
                    shown.append(data["draft_id"])
            selected = await db.get(EvidenceRow, after.content.items[2].place_evidence_id)
            assert selected
            venue = Place.model_validate(selected.payload["value"])
            assert venue.indoor and venue.district == "黄浦区" and venue.field_sources["district"]
            original = before.content.items[-1]
            dinner = after.content.items[-1]
            assert (
                dinner.place_evidence_id == original.place_evidence_id
                and dinner.start == original.start
            )
            assert dinner.start.isoformat() == "2026-12-11T18:00:00+08:00"
            assert after.validation.status != "conflict"
            from eval.grading.draft_delivery import delivered_indoor_replacement

            evidence = (
                await db.scalars(
                    select(EvidenceRow).where(EvidenceRow.session_id == context.session_id)
                )
            ).all()
            places_by_id = {
                r.id: Place.model_validate(r.payload["value"])
                for r in evidence
                if r.kind == "place"
            }
            routes_by_id = {
                r.id: RouteEstimate.model_validate(r.payload["value"])
                for r in evidence
                if r.kind == "route"
            }
            assert delivered_indoor_replacement(
                before,
                after,
                before.content.items[2].item_id,
                places_by_id,
                routes_by_id,
                shown,
                row.current_version,
            )
            # 同一预约时刻偷换餐厅，也必须失败。
            swapped = dinner.model_copy(
                update={"place_evidence_id": after.content.items[1].place_evidence_id}
            )
            faulty = after.model_copy(
                update={
                    "content": after.content.model_copy(
                        update={"items": (*after.content.items[:-1], swapped)}
                    )
                }
            )
            assert not delivered_indoor_replacement(
                before,
                faulty,
                before.content.items[2].item_id,
                places_by_id,
                routes_by_id,
                shown,
                row.current_version,
            )
        assert await version_count(travel, before.plan_id) == 0
        displayed = await PlanService(travel).get_draft(context.user_id, after.draft_id)
        cards = displayed["cards"]
        assert isinstance(cards, list)
        incoming = cards[-1]["inbound_route"]
        assert incoming["from_name"] == "黄浦样例博物馆"
        assert (incoming["minutes"], incoming["margin_minutes"], incoming["source_ref"]) == (
            18,
            42,
            "synthetic:routes",
        )
        confirmed = await PlanService(travel).confirm(context.user_id, after.draft_id)
        assert confirmed.version == 1 and await version_count(travel, before.plan_id) == 1
        with pytest.raises(ServiceError, match="旧版本"):
            await PlanService(travel).draft_locks(
                context.user_id,
                after.draft_id,
                DraftLockInput(expected_version=0, locked_item_ids=()),
            )
        await runs.close()

    runner.run(exercise())


def test_locking_visible_preview_invalidates_alternative_and_checks_ownership(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    from tests.integration.plans.test_plans import initial_draft

    runner, travel, context = travel_setup

    async def exercise() -> None:
        plan = PlanService(travel)
        before = await initial_draft(travel, context)
        # 晚生成的并列草稿未被选中；仍应从用户看到的那一份开始。
        other = await initial_draft(travel, context)
        assert other.draft_id != before.draft_id
        target = before.content.items[1]
        without_preview = StageInput.model_validate(
            {
                "change": {
                    "kind": "replace_draft_item",
                    "draft_id": before.draft_id,
                    "base_version": 0,
                    "expected_revision": 1,
                    "item_id": target.item_id,
                    "place_evidence_id": other.content.items[0].place_evidence_id,
                }
            }
        )
        with pytest.raises(ServiceError, match="打开.*预览"):
            await plan.stage(context, without_preview)
        body = DraftLockInput(expected_version=0, locked_item_ids=(target.item_id,))
        with pytest.raises(ServiceError, match="不存在"):
            await plan.draft_locks(uuid4(), before.draft_id, body)
        with pytest.raises(ServiceError, match="版本"):
            await plan.draft_locks(
                context.user_id, before.draft_id, body.model_copy(update={"expected_version": 1})
            )
        from backend.services.runs import MessageInput, RunService

        messages = RunService(travel.database)
        run = await messages.submit(
            context.user_id,
            context.session_id,
            MessageInput(
                client_message_id=uuid4(), text="请查看草稿", visible_draft_id=before.draft_id
            ),
        )
        await asyncio.gather(*tuple(messages.tasks.values()))
        with pytest.raises(ServiceError, match="页面预览"):
            await plan.stage(
                RunContext(context.user_id, context.session_id, run.run_id),
                StageInput.model_validate(
                    {
                        "change": {
                            "kind": "replace_draft_item",
                            "draft_id": other.draft_id,
                            "base_version": 0,
                            "expected_revision": 1,
                            "item_id": other.content.items[0].item_id,
                            "place_evidence_id": other.content.items[1].place_evidence_id,
                        }
                    }
                ),
            )
        await messages.close()
        locked = await plan.draft_locks(context.user_id, before.draft_id, body)
        assert locked.content.items[1].locked and locked.source_draft_id == before.draft_id
        stale = await plan.get_draft(context.user_id, before.draft_id)
        assert stale["version_changed"] and stale.get("current_draft_id") == str(locked.draft_id)
        assert (
            await plan.draft_locks(context.user_id, before.draft_id, body)
        ).draft_id == locked.draft_id
        with pytest.raises(ServiceError, match="草稿"):
            await plan.confirm(context.user_id, other.draft_id)
        payload = StageInput.model_validate(
            {
                "change": {
                    "kind": "replace_draft_item",
                    "draft_id": locked.draft_id,
                    "base_version": 0,
                    "expected_revision": 1,
                    "item_id": target.item_id,
                    "place_evidence_id": before.content.items[0].place_evidence_id,
                }
            }
        )
        with pytest.raises(ServiceError, match="解锁"):
            await plan.stage(context, payload)
        unlocked = await plan.draft_locks(
            context.user_id, locked.draft_id, DraftLockInput(expected_version=0, locked_item_ids=())
        )
        assert not unlocked.content.items[1].locked
        with pytest.raises(ServiceError, match="草稿"):
            await plan.stage(context, payload)
        saved = await plan.confirm(context.user_id, unlocked.draft_id)
        assert saved.content == unlocked.content and saved.version == 1
        assert (await plan.confirm(context.user_id, unlocked.draft_id)) == saved
        assert await version_count(travel, before.plan_id) == 1

    runner.run(exercise())


@pytest.mark.parametrize("failure", ["expired", "conditions", "missing_item"])
def test_targeted_edit_requires_fresh_owned_source(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], failure: str
) -> None:

    from tests.integration.plans.test_plans import initial_draft

    runner, travel, context = travel_setup

    async def exercise() -> None:
        source = await initial_draft(travel, context)
        target = source.content.items[1].item_id
        if failure == "expired":
            async with transaction(travel.database) as db:
                row = await db.get(PlanDraftRow, source.draft_id)
                assert row
                row.payload = {
                    **row.payload,
                    "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                }
        elif failure == "conditions":
            await travel.patch_request(
                context, RequestPatch.model_validate({"expected_revision": 1, "set": {"adults": 3}})
            )
        else:
            target = uuid4()
        with pytest.raises(ServiceError) as caught:
            await PlanService(travel).stage(
                context,
                StageInput.model_validate(
                    {
                        "change": {
                            "kind": "replace_draft_item",
                            "draft_id": source.draft_id,
                            "base_version": 0,
                            "expected_revision": 1,
                            "item_id": target,
                            "place_evidence_id": source.content.items[0].place_evidence_id,
                        }
                    }
                ),
            )
        assert (
            caught.value.reason
            == {
                "expired": "draft_expired",
                "conditions": "revision_stale",
                "missing_item": "patch_invalid",
            }[failure]
        )
        assert await version_count(travel, source.plan_id) == 0

    runner.run(exercise())
