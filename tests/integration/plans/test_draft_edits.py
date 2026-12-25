"""真实 PG 上验证改程授权、失败回滚、幂等和最终确认。"""

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal
from backend.domain.plans import InitialStage, StageInput
from backend.persistence import plans
from backend.persistence.models import EvidenceRow
from backend.services.common import ServiceError, transaction
from backend.services.plans import PlanService
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from tests.integration.user_turn import start_turn
from tests.unit.domain.test_itinerary import item, place, record

pytestmark = pytest.mark.integration


def test_edit_only_current_draft_rejects_invalid_goal_and_commits_once(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        service = PlanService(travel)
        request = await travel.read_request(context)
        park = place().model_copy(update=dict(category="park", indoor=False, opening_hours="24/7"))
        now = datetime.now(UTC)
        old = record(park, request, now=now)
        museum = record(
            park.model_copy(update=dict(place_id="museum", category="museum", indoor=True)),
            request,
            now=now,
        )
        wrong = record(park.model_copy(update=dict(place_id="park-B")), request, now=now)
        await travel.record_evidence(context, (old, museum, wrong))
        first = item(old)
        third = item(wrong, "2026-11-05T10:00+09:00", "2026-11-05T11:00+09:00")
        initial = ItineraryProposal(expected_revision=request.revision, items=(first, third))
        base = await service.stage(
            context, StageInput(change=InitialStage(kind="initial", proposal=initial))
        )
        editing = await start_turn(
            travel, context, "只把第一天上午的景点换成室内博物馆，其他不动。"
        )

        pending = (await travel.business_context(editing))["pending_draft"]
        assert isinstance(pending, dict)
        assert pending["edit_anchor"] == {
            "matches": 1,
            "item_id": str(base.content.items[0].item_id),
            "locked": False,
        }
        assert pending["edit_items"] == [
            base.content.items[0].model_dump(
                mode="json", include={"item_id", "place_evidence_id", "start", "end", "locked"}
            )
        ]

        def change(evidence_id: UUID, draft_id: UUID = base.draft_id) -> StageInput:
            return StageInput.model_validate(
                dict(
                    change=dict(
                        kind="draft_edit",
                        draft_id=draft_id,
                        expected_revision=request.revision,
                        operation=dict(
                            op="update",
                            item_id=base.content.items[0].item_id,
                            item=first.model_copy(update={"place_evidence_id": evidence_id}),
                        ),
                    )
                )
            )

        stale = change(museum.evidence_id)
        with pytest.raises(ServiceError) as outdated:
            await service.stage(
                editing,
                stale.model_copy(
                    update={
                        "change": stale.change.model_copy(
                            update={"expected_revision": request.revision + 1}
                        )
                    }
                ),
            )
        assert outdated.value.reason == "revision_stale"
        with pytest.raises(ServiceError, match="变化"):
            await service.stage(editing, change(museum.evidence_id, uuid4()))
        with pytest.raises(ServiceError, match="明确"):
            await service.stage(context, change(museum.evidence_id))
        for rejected in (
            change(old.evidence_id),
            change(wrong.evidence_id),
            StageInput(change=InitialStage(kind="initial", proposal=initial)),
        ):
            with pytest.raises(ServiceError) as error:
                await service.stage(editing, rejected)
            assert error.value.reason in {"draft_edit_goal:same_place", "draft_edit_goal:category"}
        async with transaction(travel.database) as db:
            row = await plans.latest_draft(db, editing)
            assert row and row.id == base.draft_id
        args = change(museum.evidence_id)
        result = await TravelToolExecutor(travel).execute(
            editing, "stage_plan_change", args.model_dump(mode="json")
        )
        assert result.code is None, result
        draft = await service.stage(editing, args)
        assert str(draft.draft_id) == result.data["draft_id"]
        assert draft.content.items[0].item_id == base.content.items[0].item_id
        assert draft.content.items[1] == base.content.items[1]
        assert [c.op for c in draft.changes] == ["update"]
        assert "edit_run_id" not in result.data
        with pytest.raises(ServiceError, match="变化"):
            await service.stage(editing, change(wrong.evidence_id))
        saved = await service.confirm(context.user_id, draft.draft_id)
        assert saved.version == 1
        assert [c.status for c in saved.validation.checks if c.code == "edit_scope"] == ["verified"]
        with pytest.raises(ServiceError):
            await service.stage(editing, args)

    runner.run(exercise())


@pytest.mark.parametrize("legacy", [True, False])
def test_deleted_point_must_still_be_verifiable_on_confirmation(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
    legacy: bool,
) -> None:
    runner, travel, context = travel_setup

    async def exercise() -> None:
        service = PlanService(travel)
        request = await travel.read_request(context)
        park = place().model_copy(update=dict(category="park", indoor=False, opening_hours="24/7"))
        now = datetime.now(UTC)
        old, other = (
            record(park, request, now=now),
            record(park.model_copy(update=dict(place_id="another")), request, now=now),
        )
        await travel.record_evidence(context, (old, other))
        late = item(other, "2026-11-05T10:00+09:00", "2026-11-05T11:00+09:00")
        initial = ItineraryProposal(expected_revision=request.revision, items=(item(old), late))
        result = await service.stage(
            context, StageInput(change=InitialStage(kind="initial", proposal=initial))
        )
        edit = await start_turn(travel, context, "第一天上午减掉一个点，其他别动。")
        if legacy:
            change = StageInput(
                change=InitialStage(
                    kind="initial", proposal=initial.model_copy(update={"items": (late,)})
                )
            )
        else:
            change = StageInput.model_validate(
                dict(
                    change=dict(
                        kind="draft_edit",
                        draft_id=result.draft_id,
                        expected_revision=request.revision,
                        operation=dict(op="remove", item_id=result.content.items[0].item_id),
                    )
                )
            )
        draft = await service.stage(edit, change)
        assert draft.content.items == result.content.items[1:]
        assert [c.op for c in draft.changes] == ["remove"]
        async with transaction(travel.database) as db:
            evidence = await db.get(EvidenceRow, old.evidence_id)
            assert evidence
            evidence.invalidated = True
        with pytest.raises(ServiceError) as error:
            await service.confirm(edit.user_id, draft.draft_id)
        assert error.value.reason == "evidence_stale:place"
        async with transaction(travel.database) as db:
            row = await plans.for_session(db, edit)
            assert row and row.current_version == 0

    runner.run(exercise())


def test_insert_dinner_checks_adjacent_legs_and_never_moves_original_sight(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    from backend.domain.itinerary import RouteEstimate
    from backend.domain.travel_request import RequestPatch

    runner, travel, context = travel_setup

    async def exercise() -> None:
        service = PlanService(travel)
        request = await travel.read_request(context)
        await travel.patch_request(
            context,
            RequestPatch.model_validate(
                {"expected_revision": request.revision, "set": {"transport": "walk"}}
            ),
        )
        request = await travel.read_request(context)
        park = place().model_copy(update=dict(category="park", opening_hours="24/7"))
        meal = park.model_copy(
            update=dict(place_id="dinner", category="restaurant", name="京都拉面")
        )
        now = datetime.now(UTC)
        sight, ramen = record(park, request, now=now), record(meal, request, now=now)
        first = item(sight, "2026-11-03T15:00+09:00", "2026-11-03T17:30+09:00")
        dinner = item(ramen, "2026-11-03T18:00+09:00", "2026-11-03T19:00+09:00")
        route = RouteEstimate(
            from_place_id=park.place_id,
            to_place_id=meal.place_id,
            transport="walk",
            departure=first.end,
            minutes=10,
            confidence="estimate",
        )
        good, long = (
            record(route, request, now=now),
            record(route.model_copy(update={"minutes": 45, "route_id": uuid4()}), request, now=now),
        )
        await travel.record_evidence(context, (sight, ramen, good, long))
        initial = ItineraryProposal(expected_revision=request.revision, items=(first,))
        base = await service.stage(
            context, StageInput(change=InitialStage(kind="initial", proposal=initial))
        )
        edit = await start_turn(travel, context, "第一天晚餐换成拉面，其他不动。")

        def change(route_id: UUID | None) -> StageInput:
            return StageInput.model_validate(
                dict(
                    change=dict(
                        kind="draft_edit",
                        draft_id=base.draft_id,
                        expected_revision=request.revision,
                        operation=dict(
                            op="add",
                            after_item_id=base.content.items[0].item_id,
                            item=dinner.model_copy(update={"route_evidence_id": route_id}),
                        ),
                    )
                )
            )

        for candidate, reason in (
            (None, "draft_edit_goal:routes"),
            (long.evidence_id, "draft_edit_conflict:route_gap"),
        ):
            with pytest.raises(ServiceError) as error:
                await service.stage(edit, change(candidate))
            assert error.value.reason == reason
        edited = await service.stage(edit, change(good.evidence_id))
        assert edited.content.items[0] == base.content.items[0]
        assert not edited.repairs and [c.op for c in edited.changes] == ["add"]

    runner.run(exercise())


def test_stale_draft_cannot_be_repaired_by_guessing_revisions(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext],
) -> None:
    from backend.domain.travel_request import RequestPatch

    runner, travel, ctx = travel_setup

    async def stale() -> None:
        request = await travel.read_request(ctx)
        now = datetime.now(UTC)
        old = record(place(), request, now=now)
        await travel.record_evidence(ctx, (old,))
        plan = ItineraryProposal(expected_revision=request.revision, items=(item(old),))
        base = await PlanService(travel).stage(
            ctx, StageInput(change=InitialStage(kind="initial", proposal=plan))
        )
        editing = await start_turn(travel, ctx, "只把第一天上午的景点换成室内博物馆，其他不动。")
        await travel.patch_request(
            editing,
            RequestPatch.model_validate(
                {"expected_revision": request.revision, "set": {"soft_constraints": ["午后休息"]}}
            ),
        )
        args = StageInput(change=InitialStage(kind="initial", proposal=plan)).model_dump(
            mode="json"
        )
        executor = TravelToolExecutor(travel)
        result = await executor.execute(editing, "stage_plan_change", args)
        assert result.code == "conflict" and "revision_stale" in result.detail
        assert "原草稿" in result.suggestion and "停止重试" in result.suggestion
        assert executor.stopping_error
        again = await executor.execute(editing, "stage_plan_change", args)
        assert again.detail[0] == "repeat_blocked"
        async with transaction(travel.database) as db:
            current = await plans.latest_draft(db, editing)
            assert current and current.id == base.draft_id

    runner.run(stale())
