"""同一临时库的提交前输入必须能在库销毁后原样复验，含路线与费用。"""

import json
from pathlib import Path

import pytest
from sqlalchemy import URL

from backend.adapters.evaluation_faults import evaluation_data
from backend.domain.execution import RuntimeEvent
from backend.services.decision_archive import Decision
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import TravelToolExecutor
from eval.core.cases import Case
from eval.core.database import DatabaseEvaluation
from eval.core.evaluation_world import phase2_world
from eval.v3.decision_sample import export_decisions, restore
from tests.integration.eval.test_eval_v3_smoke import in_eval_db

pytestmark = pytest.mark.integration


def test_stage_and_patch_survive_database_cleanup(postgres_url: URL, tmp_path: Path) -> None:
    path = tmp_path / "sample.inputs"

    async def exercise(b: DatabaseEvaluation) -> None:
        world = phase2_world()
        b.travel.today = lambda: world.today
        ctx = await b.prepare(
            Case(
                case_id="capture",
                source="capture",
                adaptation="one day",
                input="两个成人，安排京都一日游。",
                initial_state={
                    "request": {
                        "city": "京都",
                        "start_date": "2026-11-13",
                        "end_date": "2026-11-13",
                        "adults": 2,
                        "child_ages": [],
                        "rooms": 1,
                        "transport": "walk",
                    }
                },
            )
        )
        b.travel.live = evaluation_data("phase2-world", b.sessions.database, b.dsn(), world)
        tools = TravelToolExecutor(b.travel)
        tools.configure_skills(SkillConfig(record_decisions=True), evaluation=True)
        rev = (await b.travel.read_request(ctx)).revision
        updated = await tools.execute(
            ctx, "update_travel_request", {"expected_revision": rev, "set": {"adults": 2}}
        )
        assert not updated.code
        found = await tools.execute(
            ctx, "search_places", {"city": "京都", "query": "博物馆 美术馆", "limit": 4}
        )
        assert not found.code
        a, bid = found.evidence_ids[:2]
        start = "2026-11-13T10:00:00+09:00"
        leave = "2026-11-13T11:00:00+09:00"
        legs = await tools.execute(
            ctx,
            "estimate_routes",
            {
                "expected_revision": rev,
                "legs": [{"from_evidence_id": a, "to_evidence_id": bid, "departure": leave}],
            },
        )
        assert not legs.code
        proposal = {
            "expected_revision": rev,
            "items": [
                {"place_evidence_id": a, "start": start, "end": leave},
                {
                    "place_evidence_id": bid,
                    "route_evidence_id": legs.evidence_ids[0],
                    "start": "2026-11-13T15:00:00+09:00",
                    "end": "2026-11-13T16:00:00+09:00",
                },
            ],
        }
        result = await tools.execute(
            ctx, "stage_plan_change", {"change": {"kind": "initial", "proposal": proposal}}
        )
        assert not result.code, (result.code, result.detail)
        events = {
            ctx.run_id: [
                RuntimeEvent(ctx, "tool_finished", tool_name=name)
                for name in ("update_travel_request", "stage_plan_change")
            ]
        }
        with pytest.raises(ValueError, match="工具回执"):
            await export_decisions(b, [ctx], [ctx.run_id], path, {})
        await export_decisions(b, [ctx], [ctx.run_id], path, events)
        assert all(
            str(v) not in path.read_text() for v in (ctx.user_id, ctx.session_id, ctx.run_id)
        )
        with pytest.raises(ValueError):
            await export_decisions(b, [ctx], [ctx.run_id], path, events)

    in_eval_db(postgres_url, exercise)
    patch, stage = [
        Decision.model_validate(json.loads(s)[1]) for s in path.read_text().splitlines()
    ]
    assert patch.patch and patch.patch.set_fields.adults == 2 and not patch.checks
    assert not stage.existing_plan and stage.original and stage.checks
    assert {"place", "route"} <= {r.kind for r in stage.available}
    for index in range(len(stage.checks)):
        checked = restore(stage, index)
        assert checked.verify() == checked.report
    stage.checks[0].records = ()
    with pytest.raises(ValueError):
        restore(stage)
