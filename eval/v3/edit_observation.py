"""将脚本局改拆成原稿、当轮和最终三次观测。仅诊断，不参与判分。"""

from collections.abc import Mapping
from datetime import timedelta

from eval.v3.cases import DraftDiffCheck, V3Case
from eval.v3.edit_goals import edit_goal, in_target, scripted_goal, target_items
from eval.v3.facts import Snapshot
from eval.v3.score import Observation, run_check

INTERACTION_VERSION = "scoped-edit-v1"


def scoped_edits(case: V3Case) -> list[DraftDiffCheck]:
    return [
        check
        for check in case.checks
        if isinstance(check, DraftDiffCheck) and check.mode == "only_part" and check.require_change
    ]


def _precondition(
    check: DraftDiffCheck, text: str, before: Snapshot | None
) -> tuple[int | None, str]:
    if not before:
        return None, "step_not_run"
    if not before.draft:
        return None, "missing_draft"
    if not before.request.start_date or not check.day:
        return None, "missing_date"
    goal = check.goal or scripted_goal(text)
    if not goal:
        return None, "unlabeled_action"
    target = before.request.start_date + timedelta(days=check.day - 1)
    items = before.draft.content.items
    if any(i.place_evidence_id not in before.places and in_target(i, target, check) for i in items):
        return None, "missing_place_evidence"
    # “去掉那项”没有限定景点，餐厅等也可以是删除对象。
    candidates = (
        [i for i in items if in_target(i, target, check)]
        if goal == "remove_item"
        else target_items(check, goal, target, items, before.places)
    )
    if len(candidates) > 1:
        return len(candidates), "ambiguous_target"
    if not candidates:
        insert = goal == "ramen_dinner" and check.edit_action != "replace"
        return 0, "empty_slot" if insert else "missing_target"
    if check.edit_action == "add":
        return 1, "occupied_slot"
    return 1, "locked_target" if candidates[0].locked else "unique_target"


def _outcome(check: DraftDiffCheck, text: str, obs: Observation) -> tuple[str, str]:
    before = obs.before_steps.get(check.after_step)
    if before is None:
        return "unknown", "step_not_run"
    if obs.final_snapshot is None:
        return "unknown", "missing_snapshot"
    result, reason = edit_goal(check, text, before, obs.final_snapshot)
    if result != "pass":
        return result, reason
    # 动作达成仍需独立核对范围，包括酒店与住宿段。
    scope, _ = run_check(check, obs)
    return scope, "ok" if scope == "pass" else "scope_changed"


def _same_visits(left: Snapshot, right: Snapshot) -> bool:
    # 同类地点二次替换不能算保留，重查同一地点产生的新证据 ID 不影响判定。
    def visits(snapshot: Snapshot) -> list[tuple[object, ...]]:
        assert snapshot.draft
        return [
            (snapshot.places[i.place_evidence_id].place_id, i.start, i.end)
            for i in snapshot.draft.content.items
        ]

    return visits(left) == visits(right)


def edit_observations(
    case: V3Case, obs: Observation, after_edits: Mapping[int, Snapshot]
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for check in scoped_edits(case):
        step = check.after_step
        text = case.user_script[step - 1].say or ""
        count, condition = _precondition(check, text, obs.before_steps.get(step))
        after = after_edits.get(step)
        instant = Observation(
            before_steps=obs.before_steps,
            final_snapshot=after,
            place_identities={ref: place.place_id for ref, place in after.places.items()}
            if after
            else {},
        )
        immediate, immediate_reason = _outcome(check, text, instant)
        final, final_reason = _outcome(check, text, obs)
        retained = None
        if immediate == "pass" and final != "unknown":
            assert after and obs.final_snapshot
            retained = final == "pass" and _same_visits(after, obs.final_snapshot)
        rows.append(
            {
                "check_id": check.id,
                "after_step": step,
                "target_count": count,
                "precondition": condition,
                "immediate": immediate,
                "immediate_reason": immediate_reason,
                "final": final,
                "final_reason": final_reason,
                "retained": retained,
            }
        )
    return rows
