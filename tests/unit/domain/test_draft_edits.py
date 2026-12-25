"""用同一份草稿验证真实动作、范围保留和地点证据。"""

from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.domain.catalog import Place
from backend.domain.draft_edits import check_edit_goal, edit_goal
from backend.domain.itinerary_revision import limited_edit_target
from backend.domain.plans import (
    DraftEditStage,
    PlanContent,
    PlanItem,
    PlanPatch,
    StageInput,
    apply_draft_edit,
)
from tests.unit.domain.test_itinerary import item, place, record, request


@pytest.mark.parametrize(
    "text, target",
    [
        ("第一天上午排得太满了，减掉一个点，下午晚上照旧。", "第一天上午"),
        ("第二天上午那个景点我去过了，换一个别的，下午晚上别动。", "第二天上午"),
        ("第三天晚上的晚餐想吃拉面，换一家就行，别的不动。", "第三天晚上晚餐"),
        ("我只想看看明天的行程", None),
    ],
)
def test_limited_slots(text: str, target: str | None) -> None:
    assert limited_edit_target(text) == target


def test_draft_edit_preserves_ids_locks_and_only_relinks_successor() -> None:
    source = item(record(place()))
    earlier, original, later = (PlanItem(**source.model_dump(), locked=i != 1) for i in range(3))
    content = PlanContent(items=(earlier, original, later), hotel_evidence_id=uuid4())
    change = DraftEditStage.model_validate(
        dict(
            kind="draft_edit",
            draft_id=uuid4(),
            expected_revision=1,
            operation=dict(op="remove", item_id=original.item_id),
            next_route_evidence_id=uuid4(),
        )
    )
    assert StageInput.model_validate({"change": change}).change == change
    result = apply_draft_edit(content, change)
    assert result.items == (
        earlier,
        later.model_copy(update={"route_evidence_id": change.next_route_evidence_id}),
    )
    assert result.hotel_evidence_id == content.hotel_evidence_id
    with pytest.raises(ValueError, match="锁定"):
        apply_draft_edit(
            content,
            change.model_copy(
                update={
                    "operation": change.operation.model_copy(update={"item_id": earlier.item_id})
                }
            ),
        )
    with pytest.raises(ValidationError):
        PlanPatch.model_validate(
            dict(base_version=0, expected_revision=1, operations=[change.operation])
        )


def test_only_a_different_indoor_museum_is_a_successful_replacement() -> None:
    goal = edit_goal("只把第一天上午换成室内的博物馆，其他都别动")
    assert goal is not None
    park = place().model_copy(update={"category": "park", "indoor": False})
    old = record(park)
    old_item = item(old)
    later = item(old, "2026-11-03T14:00+09:00", "2026-11-03T15:00+09:00")
    original = PlanContent(
        items=(PlanItem(**old_item.model_dump()), PlanItem(**later.model_dump()))
    )
    museum = park.model_copy(update={"place_id": "museum", "indoor": True, "category": "museum"})
    new = record(museum)
    changed = old_item.model_copy(update={"place_evidence_id": new.evidence_id})
    before = original.proposal(1)
    after = before.model_copy(update={"items": (changed, later)})
    facts = {old.evidence_id: park, new.evidence_id: museum}
    assert check_edit_goal(goal, request(), before, after, facts).status == "verified"
    for wrong in (
        park,
        park.model_copy(update={"place_id": "different"}),
        museum.model_copy(update={"indoor": False}),
    ):
        assert (
            check_edit_goal(
                goal, request(), before, after, {**facts, new.evidence_id: wrong}
            ).status
            == "conflict"
        )
    for invalid in (
        before,
        after.model_copy(update={"items": (later,)}),
        after.model_copy(
            update={
                "items": (
                    changed,
                    later.model_copy(update={"end": later.end + timedelta(minutes=1)}),
                )
            }
        ),
    ):
        assert check_edit_goal(goal, request(), before, invalid, facts).status == "conflict"
    delete = edit_goal("第一天上午减掉一个景点，下午晚上照旧")
    assert delete is not None
    assert check_edit_goal(delete, request(), before, after, facts).status == "conflict"
    assert (
        check_edit_goal(
            delete, request(), before, before.model_copy(update={"items": (later,)}), facts
        ).status
        == "verified"
    )


def test_goal_parses_the_action_instead_of_the_whole_history() -> None:
    assert edit_goal("只把第一天上午改成下午，其他别动") is None
    assert edit_goal("第一天上午不要换景点，下午晚上照旧") is None
    goal = edit_goal("只把第一天上午那个景点换成室内博物馆，其他不要删。")
    assert goal and goal.indoor and not goal.remove and goal.categories == {"museum"}
    goal = edit_goal("第一天上午这个博物馆我去过了，换成庭园")
    assert goal and goal.categories == {"garden"}
    goal = edit_goal("第一天下午想去个室内能玩的地方，比如水族馆，其他不要动。")
    assert goal and goal.indoor and not goal.categories


def test_dinner_gap_requires_date_category_and_affected_route_evidence() -> None:
    from backend.domain.itinerary import ItineraryProposal, ValidationCheck

    park = place().model_copy(update={"category": "park"})
    ramen = park.model_copy(
        update={"category": "restaurant", "name": "京都ラーメン", "place_id": "shop"}
    )
    sight = item(record(park))
    dinner = item(record(ramen), "2026-11-03T18:30+09:00", "2026-11-03T19:30+09:00")
    before = ItineraryProposal(expected_revision=1, items=(sight,))
    after = before.model_copy(update={"items": (sight, dinner)})
    facts = {sight.place_evidence_id: park, dinner.place_evidence_id: ramen}
    goal = edit_goal("第一天晚餐想吃拉面，别的都不改。")
    assert goal
    missing = ValidationCheck(
        subject="route:0->1", code="route_missing", status="unknown", message="缺路线"
    )
    assert check_edit_goal(goal, request(), before, after, facts, (missing,)).status == "conflict"
    covered = missing.model_copy(update={"code": "route_estimate"})
    assert check_edit_goal(goal, request(), before, after, facts, (covered,)).status == "verified"
    plain = ramen.model_copy(update={"name": "普通食堂", "aliases": ()})
    assert (
        check_edit_goal(
            goal, request(), before, after, {**facts, dinner.place_evidence_id: plain}
        ).status
        == "conflict"
    )
    for prompt in ("把晚餐换成拉面", "第二天晚餐换成拉面"):
        invalid = edit_goal(prompt)
        assert (
            invalid
            and check_edit_goal(invalid, request(), before, after, facts).status == "conflict"
        )


def test_ambiguous_removal_must_not_choose_between_two_sights() -> None:
    from backend.domain.itinerary import ItineraryProposal

    park = place().model_copy(update={"category": "park"})
    museum = park.model_copy(update={"place_id": "museum", "category": "museum"})
    early = item(record(park), "2026-11-03T08:30+09:00", "2026-11-03T09:30+09:00")
    later = item(record(museum))
    before = ItineraryProposal(expected_revision=1, items=(early, later))
    after = before.model_copy(update={"items": (later,)})
    facts = {early.place_evidence_id: park, later.place_evidence_id: museum}
    ambiguous = edit_goal("第一天上午那个景点删掉")
    assert (
        ambiguous
        and check_edit_goal(ambiguous, request(), before, after, facts).status == "conflict"
    )
    generic = edit_goal("第一天上午减掉一个景点，其他照旧。")
    assert generic
    assert (
        check_edit_goal(generic, request(), before, after, facts).trace_label
        == "draft_edit_goal:ambiguous"
    )


def test_missing_is_not_a_choice_between_existing_targets() -> None:
    from backend.domain.draft_edits import edit_anchor

    park = place().model_copy(update={"category": "park"})
    first = item(record(park))
    base = PlanContent(items=(PlanItem(**first.model_dump()),))
    goal = edit_goal("只把第一天下午的景点换成博物馆，其他不动")
    assert goal
    facts = {first.place_evidence_id: park}
    check = check_edit_goal(goal, request(), base.proposal(1), base.proposal(1), facts)
    assert check.trace_label == "draft_edit_goal:absent" and "新增" in check.message
    assert edit_anchor(goal, request(), base, facts) == {"matches": 0}
    other = edit_goal("只把第一天上午的景点换成博物馆，其他不动")
    assert other
    assert edit_anchor(other, request(), base, {}) == {"matches": None}
    assert edit_anchor(other, request(), base, facts)["item_id"] == str(base.items[0].item_id)
    duplicate = base.model_copy(update={"items": (*base.items, PlanItem(**first.model_dump()))})
    assert edit_anchor(other, request(), duplicate, facts) == {"matches": 2}


def test_explicit_visit_counts_survive_request_merge_and_prevent_wrong_pace_advice() -> None:
    from backend.domain.itinerary import ItineraryProposal
    from backend.domain.travel_request import ConversationRequestPatch, apply_request_patch
    from backend.domain.validator import sightseeing_checks
    from backend.tools.grounding import reconcile_visits

    trip = request().model_copy(
        update={"hard_constraints": ("不爬山",), "soft_constraints": ("节奏：标准",)}
    )
    patch = ConversationRequestPatch.model_validate({"expected_revision": 1, "set": {}})
    revised = reconcile_visits(patch, "行程三天。第二天上午下午各一个景点，下午留两个小时。", trip)
    from backend.domain.room_choices import preserve_unmentioned_room_choices

    merged = preserve_unmentioned_room_choices(
        trip.hard_constraints, revised.set_fields.hard_constraints
    )
    updated, _ = apply_request_patch(
        trip,
        revised.model_copy(
            update={
                "set_fields": revised.set_fields.model_copy(update={"hard_constraints": merged})
            }
        ),
    )
    assert revised.explicit_fields == ("hard_constraints",)
    assert "不爬山" in updated.hard_constraints
    assert reconcile_visits(patch, "第二天上午下午各一个景点。", updated) == patch
    park = place().model_copy(update={"category": "park"})
    museum = park.model_copy(update={"place_id": "museum", "category": "museum"})
    early = item(record(park), "2026-11-04T09:00+09:00", "2026-11-04T10:00+09:00")
    late = item(record(museum), "2026-11-04T13:00+09:00", "2026-11-04T14:00+09:00")
    both = ItineraryProposal(expected_revision=2, items=(early, late))
    assert any(c.code == "pace_too_sparse" for c in sightseeing_checks(trip, both, [park, museum]))
    assert not any(
        c.code == "pace_too_sparse" for c in sightseeing_checks(updated, both, [park, museum])
    )
    for additional in (None, late):
        items = (early,) if additional is None else (early, late, late)
        places: list[Place | None] = [park] if additional is None else [park, museum, museum]
        checks = sightseeing_checks(updated, both.model_copy(update={"items": items}), places)
        assert any(
            c.code == "pace_warning"
            and "下午" in c.message
            and ("0 个" if additional is None else "2 个") in c.message
            for c in checks
        )
    for text in (
        "第二天上午下午各一个景点吗？",
        "不要第二天上午下午各一个景点。",
        "同事说，第二天上午下午各一个景点。",
        "如果不下雨，第二天上午下午各一个景点。",
        "先别改，只看下这个方案，第二天上午下午各一个景点。",
        "第二天上午下午各一个景点，算了。",
    ):
        assert reconcile_visits(patch, text, trip) == patch


def test_explicit_visit_counts_reject_unverified_slots_and_preserve_bed_change() -> None:
    from backend.domain.travel_request import ConversationRequestPatch
    from backend.tools.grounding import reconcile_visits

    current = request().model_copy(
        update={"hard_constraints": ("床型：大床", "不爬山", "第一天上午下午各一个景点")}
    )
    patch = ConversationRequestPatch.model_validate(
        {
            "expected_revision": 1,
            "set": {},
            "room_preferences": {"bed": "twin"},
            "explicit_fields": ["hard_constraints"],
        }
    )
    message = "改成双床，第二天上午和下午各一个景点。"
    fixed = reconcile_visits(patch, message, current)
    assert "床型：大床" not in fixed.set_fields.hard_constraints
    assert {"床型：双床", "第二天上午和下午各一个景点"} <= set(fixed.set_fields.hard_constraints)
    injected = ConversationRequestPatch.model_validate(
        {
            "expected_revision": 1,
            "set": {"hard_constraints": ["第二天上午和下午各一个景点"]},
            "explicit_fields": ["hard_constraints"],
        }
    )
    rejected = reconcile_visits(injected, "第二天上午一个景点，下午不要安排景点。", current)
    assert "第二天上午和下午各一个景点" not in rejected.set_fields.hard_constraints
    assert "hard_constraints" not in rejected.explicit_fields


def test_limit_request_changes_only_when_local_scope_is_actually_requested() -> None:
    from backend.domain.draft_edits import local_edit_only

    assert local_edit_only("只把第一天下午景点换成水族馆，不要重排其他项目。")
    assert local_edit_only("只把第三天午餐换一家，其他不变。")
    assert local_edit_only("只换第二天下午的景点。")
    assert not local_edit_only("只把预算改成三万日元，上午的景点不变。")
    assert not local_edit_only("只把人数改成两人，其他不变。")
    assert not local_edit_only("我想把出发日改到明天，请重排全程。")
