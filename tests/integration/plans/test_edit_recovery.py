"""仅隔离库。已查路段丢引用、缺路段、错备注、越界和反例均走真实工具。"""

import json
from uuid import UUID

import pytest
from sqlalchemy import URL

from backend.adapters.evaluation_faults import evaluation_data
from backend.domain.edit_recovery import Program
from backend.domain.plans import DraftEditStage, UpdateItem
from backend.services.travel import TravelService
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.core.evaluation_world import phase2_world
from eval.evolve.edit_program import MANUAL
from eval.v3.cases import ROOT
from eval.v3.run import create_trial_context
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.plans.test_walk_policy import latest, leg
from tests.integration.user_turn import start_turn
from tests.support.edit_seed import SCENES, EditScene, seed_edit

pytestmark = pytest.mark.integration


async def branch(
    business: DatabaseEvaluation,
    travel: TravelService,
    scene: EditScene,
    program: Program,
    *,
    missing: bool,
) -> None:
    source = await create_trial_context(business, scene.case(), phase2_world())
    base, (target, other) = await seed_edit(travel, source, scene)
    ctx = await start_turn(travel, source, scene.text)
    left, old, right = base.content.items
    candidate = old.proposed().model_copy(
        update={"place_evidence_id": target, "route_evidence_id": None, "note": None}
    )

    def args(ref: UUID) -> dict[str, object]:
        change = DraftEditStage(
            kind="draft_edit",
            draft_id=base.draft_id,
            expected_revision=base.request_revision,
            operation=UpdateItem(
                op="update",
                item_id=old.item_id,
                item=candidate.model_copy(update={"place_evidence_id": ref}),
            ),
        )
        return {"change": change.model_dump(mode="json")}

    plain = TravelToolExecutor(travel)
    tool = "stage_plan_change"
    rejected = await plain.execute(ctx, tool, args(target))
    assert rejected.code and "draft_edit_goal:note" in rejected.detail, rejected
    assert await latest(travel, ctx) == base
    executor = TravelToolExecutor(travel)
    executor.configure_skills(SkillConfig(edit_recovery=program), evaluation=True)
    denied = await executor.execute(ctx, tool, args(other))
    assert denied.code and "draft_edit_goal:destination" in denied.detail, denied
    assert await latest(travel, ctx) == base
    if not missing:
        await leg(executor, ctx, base.request_revision, left, candidate)
        await leg(executor, ctx, base.request_revision, candidate, right)
    count = executor.calls
    result = await executor.execute(ctx, tool, args(target))
    current = await latest(travel, ctx)
    if not scene.allowed:
        assert result.code and current == base
        if not missing and program != MANUAL:
            assert executor.calls == count + 1
        return
    assert "recovered_edit" in result.detail and not result.code, (scene.key, result)
    assert executor.calls == count + 1 + int(missing)
    assert current.edit_run_id == ctx.run_id and current.validation.status != "conflict"
    a, b, c = current.content.items
    assert a == left and b.route_evidence_id and c.route_evidence_id
    assert b == old.model_copy(
        update={"place_evidence_id": target, "route_evidence_id": b.route_evidence_id}
    )
    assert c == right.model_copy(update={"route_evidence_id": c.route_evidence_id})
    assert current.base_version == 0
    assert (await executor.execute(ctx, tool, args(target))).code
    assert await latest(travel, ctx) == current


def test_same_authorization_applies_to_every_recovery_program(postgres_url: URL) -> None:
    world = phase2_world()
    rules = json.loads((ROOT / "docs/phase2/evolution/edit-program/v3.json").read_bytes())["search"]
    learned = Program.model_validate({"rules": rules})

    async def exercise(business: DatabaseEvaluation) -> None:
        db = business.sessions.database
        live = evaluation_data("phase2-world", db, business.dsn(), world)
        try:
            travel = TravelService(db, live, today=lambda: world.today)
            for scene in SCENES:
                for program in (MANUAL, learned):
                    for missing in (False, True):
                        await branch(business, travel, scene, program, missing=missing)
        finally:
            await live.close()

    in_eval_db(postgres_url, exercise)
