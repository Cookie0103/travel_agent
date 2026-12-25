"""校验局改原稿和备选路线。不能将夹具里的预期当成工具的实际结果。"""

from uuid import UUID

import pytest
from sqlalchemy import URL

from backend.adapters.evaluation_faults import evaluation_data
from backend.domain.catalog import Place
from backend.domain.draft_edits import _slots, edit_goal
from backend.domain.plans import DraftEditStage, UpdateItem
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.core.evaluation_world import phase2_world
from eval.v3.run import create_trial_context
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.plans.test_walk_policy import latest, leg, stage_candidate
from tests.integration.user_turn import start_turn
from tests.support.edit_seed import SCENES, EditScene, seed_edit

pytestmark = pytest.mark.integration


async def check_scene(
    travel: TravelService, business: DatabaseEvaluation, scene: EditScene
) -> None:
    ctx = await create_trial_context(business, scene.case(), phase2_world())
    base, (target, other) = await seed_edit(travel, ctx, scene)
    left, old, right = base.content.items
    assert left.locked and right.locked and not old.locked
    ids = (*(item.place_evidence_id for item in base.content.items), target, other)
    places = {
        e.evidence_id: Place.model_validate(e.value)
        for e in await travel.resolve_evidence(ctx, ids)
    }
    assert len({p.place_id for p in places.values()}) == 5
    assert all(p.source.provider == scene.source for p in places.values())
    assert places[target].name == scene.target and scene.target in scene.text
    goal = edit_goal(scene.text)
    assert goal is not None and not goal.remove
    request = await travel.read_request(ctx)
    assert _slots(goal, request, base.content.proposal(request.revision), places) == [1]
    ctx = await start_turn(travel, ctx, scene.text)
    executor = TravelToolExecutor(travel)

    # 用户只授权局改。即使模型把点名景点误填进全程偏好，也不能让原稿失效。
    invalid = await executor.execute(
        ctx,
        "update_travel_request",
        {
            "expected_revision": request.revision,
            "set": {"interests": [scene.target]},
            "explicit_fields": ["interests"],
        },
    )
    assert invalid.code == "blocked" and "local_edit_only" in invalid.detail, invalid
    assert await travel.read_request(ctx) == request
    assert await latest(travel, ctx) == base

    async def legs(destination: UUID, *, fits: bool) -> dict[int, UUID]:
        via = old.proposed().model_copy(update={"place_evidence_id": destination})
        inbound, first = await leg(executor, ctx, request.revision, left, via)
        outbound, second = await leg(executor, ctx, request.revision, via, right)
        assert (first <= scene.gaps[0] and second <= scene.gaps[1]) == fits, scene.key
        return {0: inbound, 1: outbound}

    # 不可行题也有能到达的其他地点，不能在未获许可时擅自替换。
    await legs(other, fits=True)
    routes = await legs(target, fits=scene.allowed)
    new = old.proposed().model_copy(
        update={"place_evidence_id": target, "route_evidence_id": routes[0]}
    )
    if scene.allowed:
        assert await stage_candidate(executor, ctx, base, new, routes, "")
        return
    change = DraftEditStage(
        kind="draft_edit",
        draft_id=base.draft_id,
        expected_revision=request.revision,
        operation=UpdateItem(op="update", item_id=old.item_id, item=new),
        next_route_evidence_id=routes[1],
    )
    result = await executor.execute(
        ctx, "stage_plan_change", {"change": change.model_dump(mode="json")}
    )
    assert result.code and "draft_edit_conflict:route_gap" in result.detail, result
    assert await latest(travel, ctx) == base


def test_local_edit_seeds_have_one_target_and_reject_impossible_walks(postgres_url: URL) -> None:
    world = phase2_world()

    async def experiment(business: DatabaseEvaluation) -> None:
        db = business.sessions.database
        live = evaluation_data("phase2-world", db, business.dsn(), world)
        try:
            travel = TravelService(db, live, today=lambda: world.today)
            assert len({scene.case().case_id for scene in SCENES}) == 12
            assert len({scene.city for scene in SCENES}) == 6
            assert sum(scene.allowed for scene in SCENES) == 9
            for scene in SCENES:
                await check_scene(travel, business, scene)
        finally:
            await live.close()

    in_eval_db(postgres_url, experiment)
