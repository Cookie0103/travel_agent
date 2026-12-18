"""同一 PostgreSQL 草稿与三段步行查询额度。分别改变路段或候选顺序。"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import copy
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import httpx
import pytest
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.adapters.evaluation_faults import evaluation_data
from backend.domain.catalog import Place
from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal, ProposedItem, RouteInput, RouteLeg
from backend.domain.plans import DraftEditStage, InitialStage, PlanDraft, UpdateItem
from backend.persistence import plans
from backend.persistence.database import Database
from backend.persistence.models import EvidenceRow
from backend.persistence.travel import owned_request
from backend.services.hotel_selection import skip_hotels
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.core.evaluation_world import phase2_world
from eval.evolve.edit_world import Scenario, original, venue
from eval.evolve.walk_choice import Choice, fit_choice
from eval.evolve.walk_policy import fit, pace_first
from eval.evolve.walk_world import Anchors, Gaps
from eval.v3.run import create_trial_context
from tests.integration.eval.test_eval_v3_smoke import in_eval_db, make
from tests.integration.user_turn import start_turn
from tests.unit.domain.test_itinerary import record

pytestmark = pytest.mark.integration
type Order = Callable[[Gaps, Anchors], bool]
type Fault = Literal["locked", "stale", ""]
SCENE = Scenario(0, "京都", (25, 25), ())
PROMPT = "只把第一天上午的景点换成室内博物馆，先试甲馆，不合适就试乙馆。其他不要动。"
FLEXIBLE = "只把第一天上午的景点换成室内博物馆，甲乙两家都行，没有优先顺序。其他不要动。"


@pytest.fixture(scope="module")
def learned_choice() -> Choice:
    return fit_choice()


@pytest.fixture(scope="module")
def learned() -> Order:
    rule = fit()
    return lambda gaps, points: rule.outbound_first(gaps, points, transport="walk")


async def leg(
    executor: TravelToolExecutor,
    context: RunContext,
    revision: int,
    start: ProposedItem,
    end: ProposedItem,
) -> tuple[UUID, int]:
    route = RouteLeg(
        from_evidence_id=start.place_evidence_id,
        to_evidence_id=end.place_evidence_id,
        departure=start.end,
    )
    args = RouteInput(expected_revision=revision, legs=(route,))
    result = await executor.execute(context, "estimate_routes", args.model_dump(mode="json"))
    assert result.code is None and result.data_mode == "synthetic", result
    (key,) = result.evidence_ids
    rows = result.data["routes"]
    assert isinstance(rows, list) and len(rows) == 1
    assert rows[0]["transport"] == "walk" and isinstance(rows[0]["minutes"], int)
    return UUID(key), rows[0]["minutes"]


async def latest(travel: TravelService, context: RunContext) -> PlanDraft:
    async with travel.database.sessions.begin() as db:
        row = await plans.latest_draft(db, context)
        assert row and row.confirmed_version is None
        return PlanDraft.model_validate(row.payload)


async def lock_items(
    travel: TravelService, context: RunContext, base: PlanDraft, *, target: bool = False
) -> None:
    # 产品的锁定页面只面向正式行程。夹具在已有草稿上加锁，不跳过工具验证。
    items = tuple(
        item.model_copy(update={"locked": target or n != 1})
        for n, item in enumerate(base.content.items)
    )
    content = base.content.model_copy(update={"items": items})
    async with travel.database.sessions.begin() as db:
        row = await plans.latest_draft(db, context)
        assert row and row.id == base.draft_id
        row.payload = {**row.payload, "content": content.model_dump(mode="json")}


async def seed(
    travel: TravelService,
    context: RunContext,
    first_lat: float,
    *,
    nearby_stations: bool,
    gaps: Gaps = SCENE.gaps,
    origin: tuple[float, float] = (35.0, 135.75),
    old_name: str = "旧景点",
    museums: tuple[str, str] = ("甲馆", "乙馆"),
) -> tuple[PlanDraft, tuple[UUID, UUID]]:
    request = await travel.read_request(context)
    async with travel.database.sessions.begin() as db:
        current = await owned_request(db, context)
        assert current
        skip_hotels(current, request)
    # 路段顺序对照中，两站相距约三公里。候选顺序对照中，两站相距约 890 米。
    # 乙馆和原景点都在中间，甲馆靠近其中一站。
    half = 0.004 if nearby_stations else 0.014
    lat, lng = origin
    assert request.city
    scene = Scenario(0, request.city, gaps, ())
    b_longitude = round(lng + (0.001 if nearby_stations else 0.003), 9)
    refs = []
    now = datetime.now(UTC)
    for index, latitude in enumerate((lat, lat + half, lat + 2 * half, first_lat, lat + half), 1):
        place = venue(scene, UUID(int=index), now).model_copy(
            update={
                "latitude": latitude,
                "longitude": b_longitude if index == 5 else lng,
                "name": ("前站", old_name, "后站", *museums)[index - 1],
            }
        )
        refs.append(
            record(place, request).model_copy(
                update={
                    "provider": "synthetic",
                    "data_mode": "synthetic",
                    "source_ref": "synthetic:walk",
                    "retrieved_at": now,
                    "valid_until": now + timedelta(minutes=5),
                }
            )
        )
    await travel.record_evidence(context, refs)
    executor = TravelToolExecutor(travel)
    items: list[ProposedItem] = []
    for index, source in enumerate(original(scene).items):
        item = source.proposed().model_copy(update={"place_evidence_id": refs[index].evidence_id})
        if items:
            key, minutes = await leg(executor, context, request.revision, items[-1], item)
            assert minutes <= gaps[index - 1]
            item = item.model_copy(update={"route_evidence_id": key})
        items.append(item)
    proposal = ItineraryProposal(expected_revision=request.revision, items=tuple(items))
    change = InitialStage(kind="initial", proposal=proposal)
    result = await executor.execute(
        context, "stage_plan_change", {"change": change.model_dump(mode="json")}
    )
    assert result.code is None, result
    assert executor.calls == 3  # 建立原稿用两次路线工具和一次暂存，独立于各改程分支。
    base = await latest(travel, context)
    assert str(base.draft_id) == result.data["draft_id"] and base.validation.status != "conflict"
    await lock_items(travel, context, base)
    return await latest(travel, context), (refs[3].evidence_id, refs[4].evidence_id)


async def attempt(
    executor: TravelToolExecutor,
    context: RunContext,
    base: PlanDraft,
    choices: tuple[UUID, UUID],
    order: Order | None,
    fault: Fault,
    chooser: Choice | None,
    interchangeable: bool,
) -> bool:
    travel = executor.travel
    assert await latest(travel, context) == base
    left, old, right = base.content.items
    facts = await travel.resolve_evidence(
        context, (left.place_evidence_id, right.place_evidence_id, *choices)
    )
    points = {}
    for fact in facts:
        place = Place.model_validate(fact.value)
        points[fact.evidence_id] = (place.latitude, place.longitude)
    # 是否允许交换是测试脚本给出的显式标签。这里只验证策略遵守许可，不测自然语言识别。
    assert not (order and chooser)
    swap = False
    if chooser:
        swap = chooser.swap(
            SCENE.gaps,
            (
                points[left.place_evidence_id],
                points[right.place_evidence_id],
                points[choices[0]],
                points[choices[1]],
            ),
            transport="walk",
            interchangeable=interchangeable,
        )
        if not interchangeable:
            assert not swap
    queried = 0
    for choice in choices[::-1] if swap else choices:
        new = old.proposed().model_copy(
            update={"place_evidence_id": choice, "route_evidence_id": None}
        )
        # 仅 V2 有路段策略，乙馆固定先查来程。V3 两馆都先查来程。
        outward = (
            order is not None
            and choice == choices[0]
            and order(
                SCENE.gaps,
                (points[left.place_evidence_id], points[right.place_evidence_id], points[choice]),
            )
        )
        legs = ((left, new), (new, right))
        routes = {}
        for direction in (1, 0) if outward else (0, 1):
            if queried == 3:
                assert not fault and choice == choices[1] and direction == 1
                return False
            evidence, minutes = await leg(
                executor, context, base.request_revision, *legs[direction]
            )
            queried += 1
            if minutes > SCENE.gaps[direction]:
                assert choice == choices[0] and minutes > 30
                break
            routes[direction] = evidence
        else:
            assert choice == choices[1] and queried == (2 if swap else 3)
            return await stage_candidate(executor, context, base, new, routes, fault)
    pytest.fail("未找到几何上可行的乙馆")


async def stage_candidate(
    executor: TravelToolExecutor,
    context: RunContext,
    base: PlanDraft,
    new: ProposedItem,
    routes: dict[int, UUID],
    fault: Fault,
) -> bool:
    travel = executor.travel
    left, old, right = base.content.items
    # 模拟查询结束后、提交前目标被锁定或证据失效。
    if fault == "locked":
        await lock_items(travel, context, base, target=True)
    elif fault == "stale":
        async with travel.database.sessions.begin() as db:
            route = await db.get(EvidenceRow, routes[1])
            assert route
            route.invalidated = True
    candidate = new.model_copy(update={"route_evidence_id": routes[0]})
    change = DraftEditStage(
        kind="draft_edit",
        draft_id=base.draft_id,
        expected_revision=base.request_revision,
        operation=UpdateItem(op="update", item_id=old.item_id, item=candidate),
        next_route_evidence_id=routes[1],
    )
    result = await executor.execute(
        context, "stage_plan_change", {"change": change.model_dump(mode="json")}
    )
    current = await latest(travel, context)
    if fault:
        reason = "patch_item_locked" if fault == "locked" else "evidence_stale:route"
        assert result.code and reason in result.detail, result
        assert current.draft_id == base.draft_id
        return False
    assert result.code is None and str(current.draft_id) == result.data["draft_id"], result
    assert current.validation.status != "conflict" and not current.repairs
    assert any(c.code == "edit_scope" and c.status == "verified" for c in current.validation.checks)
    assert [(c.op, c.item_id) for c in current.changes] == [
        ("update", old.item_id),
        ("update", right.item_id),
    ]
    assert current.content.items == (
        left,
        old.model_copy(
            update={"place_evidence_id": new.place_evidence_id, "route_evidence_id": routes[0]}
        ),
        right.model_copy(update={"route_evidence_id": routes[1]}),
    )
    return True


@pytest.mark.parametrize(
    ("latitude", "fixed_success"),
    [(34.996, False), (35.032, True)],
    ids=["outbound_too_far", "inbound_too_far"],
)
def test_paired_walk_order_on_same_draft(
    postgres_url: URL, latitude: float, fixed_success: bool, learned: Order
) -> None:
    replay(postgres_url, latitude, PROMPT, fixed_success=fixed_success, learned=learned)


@pytest.mark.parametrize(
    ("prompt", "interchangeable"),
    [(FLEXIBLE, True), (PROMPT, False)],
    ids=["equivalent", "prefer_first"],
)
def test_paired_walk_choice_on_same_draft(
    postgres_url: URL, prompt: str, interchangeable: bool, learned_choice: Choice
) -> None:
    # 甲馆来程约 1.9 公里、去程约 2.8 公里。乙馆两段各约 450 米，
    # 25 分钟空档对应直线所需速度约 18 米/分钟。两种用户原话共用相同几何。
    replay(
        postgres_url,
        34.983,
        prompt,
        fixed_success=False,
        chooser=learned_choice,
        interchangeable=interchangeable,
    )


def replay(
    postgres_url: URL,
    latitude: float,
    prompt: str,
    *,
    fixed_success: bool,
    learned: Order | None = None,
    chooser: Choice | None = None,
    interchangeable: bool = False,
) -> None:
    assert (learned is None) != (chooser is None)
    world = phase2_world()
    case = make(world="phase2", user_script=[{"say": prompt}])

    async def experiment(business: DatabaseEvaluation) -> None:
        db = business.sessions.database
        requests: list[str | None] = []

        async def observe(request: httpx.Request) -> None:
            requests.append(request.url.host)

        @asynccontextmanager
        async def supplier(database: Database) -> AsyncIterator[TravelService]:
            # 所有地点和原始路段都是合成证据，已完整落库。分支不共享缓存、计数器和 HTTP 客户端。
            live = evaluation_data("phase2-world", database, business.dsn(), world)
            try:
                assert not live.evidence and not live.usage.used
                live.http.event_hooks["request"].append(observe)
                yield TravelService(database, live, today=lambda: world.today)
            finally:
                await live.close()

        async with supplier(db) as travel:
            source = await create_trial_context(business, case, world)
            base, choices = await seed(
                travel, source, latitude, nearby_stations=chooser is not None
            )
            assert requests == ["routes.googleapis.com"] * 2
            edit = await start_turn(travel, source, prompt)
            assert await travel.trusted_user_text(edit) == prompt

            async def paired(
                order: Order | None = None,
                fault: Fault = "",
                *,
                rule: Choice | None = None,
                commit: bool = False,
            ) -> bool:
                start = len(requests)
                # 同一行、同一版本、同一批证据。对照分支回滚，最后一个分支提交后跨连接复核。
                async with db.engine.connect() as connection:
                    await connection.begin()
                    branch = copy(db)
                    branch.sessions = async_sessionmaker(
                        connection,
                        expire_on_commit=False,
                        join_transaction_mode="create_savepoint",
                    )
                    async with supplier(branch) as isolated:
                        executor = TravelToolExecutor(isolated)
                        success = await attempt(
                            executor, edit, base, choices, order, fault, rule, interchangeable
                        )
                        # HTTP 仅有路线查询。暂存成功或被锁/过期拒绝都另计一次工具往返。
                        http_count = 2 if rule and interchangeable else 3
                        assert requests[start:] == ["routes.googleapis.com"] * http_count
                        assert executor.calls == http_count + int(success or bool(fault))
                        if not success:
                            assert (await latest(isolated, edit)).draft_id == base.draft_id
                    if commit:
                        await connection.commit()
                return success

            assert await paired() == fixed_success
            if learned is not None:
                assert await paired(pace_first)
            if not interchangeable and chooser:
                assert not await paired(rule=chooser, commit=True)
                assert await latest(travel, edit) == base
                return
            assert not await paired(learned, "locked", rule=chooser)
            assert not await paired(learned, "stale", rule=chooser)
            assert await paired(learned, rule=chooser, commit=True)
            persisted = await latest(travel, edit)
            assert (
                persisted.draft_id != base.draft_id
                and persisted.content.items[1].place_evidence_id == choices[1]
            )

    in_eval_db(postgres_url, experiment)


def test_transfer_pages_and_route_proof_use_current_draft(postgres_url: URL) -> None:
    from backend.domain.execution import RuntimeEvent
    from backend.domain.travel_request import city_key
    from eval.evolve.city_trials import city_batch, city_trip, route_audit
    from scripts.live.walk_replay import page_data, sections, view_data
    from tests.integration.eval.test_eval_v3_smoke import REQUEST

    world = phase2_world()
    rule = fit_choice()

    async def experiment(business: DatabaseEvaluation) -> None:
        db = business.sessions.database
        live = evaluation_data("phase2-world", db, business.dsn(), world)
        try:
            travel = TravelService(db, live, today=lambda: world.today)
            for spec in city_batch(1, transfer=True)[::2]:
                c = city_trip(spec)
                request = {**REQUEST, "city": city_key(c.city), "end_date": "2026-11-05"}
                case = make(
                    world="phase2",
                    setup={"request": request},
                    user_script=[{"say": c.first}, {"say": c.second}],
                )
                ctx = await create_trial_context(business, case, world)
                base, choices = await seed(
                    travel,
                    ctx,
                    c.lat + c.offset,
                    nearby_stations=True,
                    gaps=c.gaps,
                    origin=(c.lat, c.lng),
                    old_name=c.park,
                    museums=("海风馆", "松影馆"),
                )
                left, old, right = base.content.items
                ids = tuple(i.place_evidence_id for i in base.content.items) + choices
                facts = {
                    e.evidence_id: Place.model_validate(e.value)
                    for e in await travel.resolve_evidence(ctx, ids)
                }
                assert facts[old.place_evidence_id].city == request["city"]
                snap, swap = page_data(base, facts, choices, rule, c.gaps, "F", c.free)
                assert not swap or c.free
                view = view_data(snap, base, facts, sections("F"))
                assert c.park in view and "place_name" in view and "current_place" not in view
                assert all(str(k) not in view for k in choices)
                assert "海风馆" not in view and "改程核对" not in view
                executor = TravelToolExecutor(travel)
                target = old.model_copy(update={"place_evidence_id": choices[0]})
                leg1, t1 = await leg(executor, ctx, base.request_revision, left, target)
                leg2, t2 = await leg(executor, ctx, base.request_revision, target, right)
                ev = RuntimeEvent(
                    ctx,
                    "tool_finished",
                    tool_name="estimate_routes",
                    evidence_ids=(str(leg1), str(leg2)),
                )
                done = RuntimeEvent(ctx, "tool_finished", tool_name="stage_plan_change")
                proof = await route_audit(travel, [ev, done], base, base, facts, choices)
                assert (t1 <= c.gaps[0] and t2 <= c.gaps[1]) == (c.goal != "either")
                assert proof["first_too_far"] == (c.goal == "either")
                assert proof["feasible"] == ([] if c.goal == "either" else [0])
                late = await route_audit(travel, [done, ev], base, base, facts, choices)
                assert not late["first_too_far"] and not late["feasible"]
        finally:
            await live.close()

    in_eval_db(postgres_url, experiment)


def test_scoped_stage_rejects_alternate_venue_without_writing(postgres_url: URL) -> None:
    from eval.evolve.walk_permit import PlaceEditPermit

    world = phase2_world()
    prompt = "请把第一天上午的公园换成室内博物馆，只去海风馆，其他的都不动。"
    case = make(world="phase2", user_script=[{"say": prompt}])

    async def experiment(business: DatabaseEvaluation) -> None:
        db = business.sessions.database
        live = evaluation_data("phase2-world", db, business.dsn(), world)
        try:
            travel = TravelService(db, live, today=lambda: world.today)
            source = await create_trial_context(business, case, world)
            base, choices = await seed(
                travel,
                source,
                35.004,
                nearby_stations=True,
                old_name="公园",
                museums=("海风馆", "目录外展馆"),
            )
            ctx = await start_turn(travel, source, prompt)
            executor = TravelToolExecutor(travel)
            left, old, right = base.content.items
            permit = PlaceEditPermit(ctx, base, old.item_id, frozenset({choices[0]}))

            async def change(place: UUID) -> DraftEditStage:
                new = old.proposed().model_copy(update={"place_evidence_id": place})
                a, _ = await leg(executor, ctx, base.request_revision, left, new)
                b, _ = await leg(executor, ctx, base.request_revision, new, right)
                item = new.model_copy(update={"route_evidence_id": a})
                return DraftEditStage(
                    kind="draft_edit",
                    draft_id=base.draft_id,
                    expected_revision=base.request_revision,
                    next_route_evidence_id=b,
                    operation=UpdateItem(op="update", item_id=old.item_id, item=item),
                )

            alt = await change(choices[1])
            denied = await permit.stage(executor, ctx, alt)
            assert denied.code == "blocked" and "outside_selection" in denied.detail
            assert await latest(travel, ctx) == base
            ok = await change(choices[0])
            assert isinstance(ok.operation, UpdateItem)
            changed = ok.operation.item.model_copy(update={"note": "附带说明"})
            op = ok.operation.model_copy(update={"item": changed})
            extra = ok.model_copy(update={"operation": op})
            assert (await permit.stage(executor, ctx, extra)).code == "blocked"
            rain = ok.operation.item.model_copy(
                update={"rain_alternative_place_evidence_id": choices[1]}
            )
            changed_op = ok.operation.model_copy(update={"item": rain})
            assert not permit.allows(ctx, ok.model_copy(update={"operation": changed_op}))
            assert (await permit.stage(executor, source, ok)).code == "blocked"
            stale = ok.model_copy(update={"expected_revision": ok.expected_revision + 1})
            assert not permit.allows(ctx, stale)
            assert not permit.allows(ctx, ok.model_copy(update={"draft_id": UUID(int=7)}))
            other_item = ok.operation.model_copy(update={"item_id": left.item_id})
            assert not permit.allows(ctx, ok.model_copy(update={"operation": other_item}))
            assert await latest(travel, ctx) == base
            result = await permit.stage(executor, ctx, ok)
            assert result.code is None, result
            persisted = await latest(travel, ctx)
            assert persisted.content.items[1].place_evidence_id == choices[0]
        finally:
            await live.close()

    in_eval_db(postgres_url, experiment)
