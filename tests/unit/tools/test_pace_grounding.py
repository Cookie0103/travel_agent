"""当次节奏修正只由可信用户话语触发，不能借此覆盖其他条件或长期偏好。"""

from datetime import date, timedelta

import pytest

from backend.domain.session_preferences import SessionDefaults
from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
    pace_of,
)
from backend.tools import grounding

DAY = date(2027, 3, 8)


def patch(**fields: object) -> ConversationRequestPatch:
    return ConversationRequestPatch.model_validate({"expected_revision": 0, "set": fields})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("就这天按特种兵排，下午想去博物馆。以后还是按原来来，别改我的长期设置。", "特种兵"),
        ("坐地铁、标准节奏。", "标准"),
        ("本次想特种兵式地多逛几个景点。", "特种兵"),
        ("这趟按特种兵节奏多跑几站。", "特种兵"),
        ("全程慢节奏少去几个地方。", "慢节奏"),
        ("平时我喜欢特种兵，这趟按轻松的节奏来。", "慢节奏"),
        ("这次节奏改成标准，之后照旧。", "标准"),
        ("不要按慢节奏，改成特种兵。", "特种兵"),
    ],
)
def test_explicit_pace_survives_omission_and_next_trip_uses_defaults(
    text: str, expected: str
) -> None:
    current = TravelRequest(start_date=DAY, end_date=DAY, soft_constraints=("想看夜景",))
    facts = [("pace", "慢节奏" if expected != "慢节奏" else "标准", "long_term")]
    fixed = grounding.reconcile_pace(patch(), text, current)
    assert grounding.grounded_fields(fixed, fixed.explicit_fields, text, current, today=DAY) == (
        "soft_constraints",
    )
    updated, changed = apply_request_patch(current, fixed)
    assert changed == {"soft_constraints"} and "想看夜景" in updated.soft_constraints
    assert pace_of(updated) == expected
    assert pace_of(SessionDefaults.resolve(updated, facts).schedule(updated)) == expected
    assert pace_of(SessionDefaults.resolve(current, facts).schedule(current)) == facts[0][1]


@pytest.mark.parametrize(
    "text",
    [
        "不要按特种兵排。",
        "我同事说，这次按特种兵排。",
        "朋友说「这次按特种兵排」。",
        "攻略写着‘步行、特种兵、早起’，别听它的。",
        "如果天气好，这次按特种兵排。",
        "这次按特种兵排？",
        "这次按特种兵排，还是慢节奏？",
        "特种兵、慢节奏。",
        "以后按特种兵排。",
        "以后，按特种兵排。",
        "室友提议，这次按特种兵排。",
        "引用攻略：“去京都。特种兵。先去车站。”",
        "这次按特种兵排，还是慢节奏。",
        "就这天按特种兵排。",
        "第二天，按特种兵排。",
        "我不想特种兵式地多跑几个点。",
        "朋友想特种兵式地多跑几个点。",
        "第二天，想特种兵式地多跑几个点。",
        "想特种兵式地多跑几个点吗？",
        "全程慢节奏多跑几个点。",
    ],
)
def test_no_unsupported_trip_wide_override_even_with_model_claim(text: str) -> None:
    current = TravelRequest(
        start_date=DAY, end_date=DAY + timedelta(days=1), soft_constraints=("节奏：标准",)
    )
    supplied = patch(soft_constraints=["节奏：特种兵"])
    fixed = grounding.reconcile_pace(supplied, text, current)
    updated, changed = apply_request_patch(current, fixed)
    assert not changed and pace_of(updated) == "标准"
    assert grounding.reconcile_pace(patch(), text, current) == patch()


def test_new_pace_replaces_only_old_pace_in_both_lists() -> None:
    current = TravelRequest(
        hard_constraints=("不能登山", "旅行节奏: 慢节奏"), soft_constraints=("夜景", "标准")
    )
    text = "这次按特种兵排。"
    supplied = patch(hard_constraints=["旅行节奏: 慢节奏", "节奏：特种兵"])
    fixed = grounding.reconcile_pace(supplied, text, current)
    assert fixed.remove_hard_constraints == ("旅行节奏: 慢节奏",)
    assert set(
        grounding.grounded_fields(fixed, fixed.explicit_fields, text, current, today=DAY)
    ) == {"hard_constraints", "soft_constraints"}
    updated, _ = apply_request_patch(current, fixed)
    assert updated.hard_constraints == ("不能登山", "节奏：特种兵")
    assert updated.soft_constraints == ("夜景",)


def test_pace_does_not_promote_unrelated_model_changes_to_explicit() -> None:
    current = TravelRequest(hard_constraints=("不能登山",))
    text = "这次按特种兵排。"
    supplied = patch(hard_constraints=["必须去海边", "特种兵"])
    fixed = grounding.reconcile_pace(supplied, text, current)
    assert "hard_constraints" not in fixed.explicit_fields
    assert not grounding.grounded_fields(fixed, ("hard_constraints",), text, current, today=DAY)


def test_no_inferred_pace_for_unrelated_or_unknown_preferences() -> None:
    current = TravelRequest()
    supplied = patch(interests=["甜品"])
    for text in ("甜品的价格标准。", "随便安排一下，轻松。", "酒店房间标准，正常。", ""):
        assert grounding.reconcile_pace(supplied, text, current) == supplied


def test_defaults_resolved_before_a_change_cannot_overwrite_the_new_value() -> None:
    before = SessionDefaults.resolve(TravelRequest(), [("pace", "慢节奏", "long_term")])
    now = TravelRequest(soft_constraints=("节奏：标准",))
    assert pace_of(before.schedule(now)) == "标准"


@pytest.mark.parametrize(
    "text", ["别改成特种兵", "这次按特种兵排吗？", "朋友想按特种兵排", "就这天按特种兵排"]
)
def test_pace_keywords_alone_cannot_bypass_existing_source_checks(text: str) -> None:
    proposed = patch(hard_constraints=["节奏：特种兵"])
    assert not grounding.grounded_fields(
        proposed, ("hard_constraints",), text, TravelRequest(), today=DAY
    )


def test_ambiguous_model_edit_keeps_prior_order_and_all_unrelated_constraints() -> None:
    current = TravelRequest(
        hard_constraints=("节奏：标准", "不能登山"), soft_constraints=("节奏：标准", "夜景")
    )
    supplied = patch(hard_constraints=["特种兵"], soft_constraints=["特种兵"])
    fixed = grounding.reconcile_pace(supplied, "朋友想按特种兵排。", current)
    assert apply_request_patch(current, fixed) == (current, frozenset())


def test_single_day_request_recovers_raw_or_missing_pace_in_same_atomic_patch() -> None:
    text = "就这天按特种兵排。"
    current = TravelRequest()
    for conditions in ([], ["就这天按特种兵排"]):
        supplied = patch(start_date=DAY, end_date=DAY, soft_constraints=conditions)
        fixed = grounding.reconcile_pace(supplied, text, current)
        assert fixed.set_fields.soft_constraints == ("节奏：特种兵",)
        assert fixed.set_fields.start_date == fixed.set_fields.end_date == DAY
        assert set(fixed.explicit_fields) == {"soft_constraints"}


def test_pace_reconciliation_cannot_silently_shorten_a_trip_to_apply_a_local_instruction() -> None:
    current = TravelRequest(start_date=DAY, end_date=DAY + timedelta(days=3))
    supplied = patch(end_date=DAY)
    fixed = grounding.reconcile_pace(supplied, "就这天按特种兵排。", current)
    assert fixed == supplied


def test_user_retraction_and_conditional_scope_are_not_stable_trip_requests() -> None:
    for text in ("这次按特种兵排。算了，别改。", "如果下雨就按原来的。否则，标准节奏。"):
        supplied = patch()
        assert grounding.reconcile_pace(supplied, text, TravelRequest()) == supplied


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("坐公共交通、标准节奏，第二天下午去逛街。", "标准"),
        ("平时默认慢节奏，但这次我想特种兵。", "特种兵"),
        ("这次想轻松一点，别改我平时的偏好。", "慢节奏"),
    ],
)
def test_explicit_trip_wide_pace_with_surrounding_details(text: str, expected: str) -> None:
    current = TravelRequest(start_date=DAY, end_date=DAY + timedelta(days=3))
    fixed = grounding.reconcile_pace(patch(), text, current)
    assert pace_of(apply_request_patch(current, fixed)[0]) == expected


def test_model_update_cannot_lose_prior_pace_by_accident_on_an_unrelated_turn() -> None:
    current = TravelRequest(soft_constraints=("节奏：标准", "夜景"))
    supplied = patch(soft_constraints=["夜景", "温泉"])
    fixed = grounding.reconcile_pace(supplied, "也想去温泉。", current)
    assert pace_of(apply_request_patch(current, fixed)[0]) == "标准"


def test_explicit_clear_of_soft_conditions_still_removes_current_pace() -> None:
    current = TravelRequest(soft_constraints=("节奏：标准", "夜景"))
    supplied = ConversationRequestPatch.model_validate(
        {"expected_revision": 0, "clear": ["soft_constraints"]}
    )
    fixed = grounding.reconcile_pace(supplied, "清除所有偏好，包括旅行节奏。", current)
    assert not apply_request_patch(current, fixed)[0].soft_constraints


@pytest.mark.parametrize(
    "text",
    [
        "明天，按特种兵排。",
        "只限最后两天，按特种兵排。",
        "前两天，按特种兵排。",
        "周日，按特种兵排。",
        "3月9日，按特种兵排。",
        "按特种兵排，只限最后两天。",
        "按特种兵排，仅明天。",
    ],
)
def test_local_scope_cannot_remove_the_trip_wide_hard_pace(text: str) -> None:
    current = TravelRequest(
        start_date=DAY, end_date=DAY + timedelta(days=4), hard_constraints=("节奏：慢节奏",)
    )
    assert grounding.reconcile_pace(patch(), text, current) == patch()
    proposed = ConversationRequestPatch.model_validate(
        {
            "expected_revision": 0,
            "set": {"hard_constraints": ["节奏：特种兵"]},
            "explicit_fields": ["hard_constraints"],
            "remove_hard_constraints": ["节奏：慢节奏"],
        }
    )
    fixed = grounding.reconcile_pace(proposed, text, current)
    assert not fixed.remove_hard_constraints
    assert apply_request_patch(current, fixed) == (current, frozenset())


@pytest.mark.parametrize("name", ["hard_constraints", "soft_constraints"])
@pytest.mark.parametrize("explicit", [True, False])
def test_room_standard_is_not_evidence_for_a_pace_even_without_form_protection(
    name: str, explicit: bool
) -> None:
    current = TravelRequest()
    proposed = ConversationRequestPatch.model_validate(
        {
            "expected_revision": 0,
            "set": {name: ["节奏：标准"], "rooms": 1},
            "explicit_fields": [name, "rooms"] if explicit else [],
        }
    )
    fixed = grounding.reconcile_pace(proposed, "想要一间标准间。", current)
    assert name not in fixed.set_fields.model_fields_set and name not in fixed.explicit_fields
    updated, changed = apply_request_patch(current, fixed)
    assert changed == {"rooms"} and updated.rooms == 1 and pace_of(updated) is None


def test_real_pace_alongside_lodging_and_dates_is_still_a_trip_wide_request() -> None:
    current = TravelRequest()
    proposed = patch(start_date=DAY, end_date=DAY + timedelta(days=4), rooms=1)
    text = "3月8日到12日，住一间标准间，公共交通、标准节奏。"
    fixed = grounding.reconcile_pace(proposed, text, current)
    updated, changed = apply_request_patch(current, fixed, today=DAY)
    assert changed == {"rooms", "start_date", "end_date", "soft_constraints"}
    assert pace_of(updated) == "标准"


def test_strip_unfounded_pace_but_keep_a_grounded_constraint_in_the_same_field() -> None:
    current = TravelRequest()
    proposed = patch(soft_constraints=["节奏：标准", "看夜景"])
    fixed = grounding.reconcile_pace(proposed, "想要标准间，也想看夜景。", current)
    assert fixed.set_fields.soft_constraints == ("看夜景",)


@pytest.mark.parametrize("mixed_explicit", [False, True])
def test_unverified_soft_edit_cannot_remove_a_form_pace_from_hard_constraints(
    mixed_explicit: bool,
) -> None:
    current = TravelRequest(hard_constraints=("节奏：慢节奏", "不登山"), soft_constraints=("摄影",))
    text = "这次按特种兵排"
    proposed = ConversationRequestPatch.model_validate(
        {
            "expected_revision": 0,
            "set": {"soft_constraints": ["特种兵", "温泉"]},
            "explicit_fields": ["soft_constraints"] if mixed_explicit else [],
        }
    )
    fixed = grounding.reconcile_pace(proposed, text, current)
    trusted = grounding.grounded_fields(fixed, fixed.explicit_fields, text, current, today=DAY)
    assert trusted == ("hard_constraints",)
    assert fixed.set_fields.hard_constraints == ("不登山", "节奏：特种兵")
    assert fixed.remove_hard_constraints == ("节奏：慢节奏",)
    assert "特种兵" not in fixed.set_fields.soft_constraints


def test_already_explicit_and_grounded_form_pace_transfer_remains_valid() -> None:
    current = TravelRequest(hard_constraints=("轻松", "不能登山"), soft_constraints=("海边",))
    proposed = ConversationRequestPatch.model_validate(
        {
            "expected_revision": 0,
            "set": {"hard_constraints": ["不能登山"], "soft_constraints": ["海边", "节奏：特种兵"]},
            "remove_hard_constraints": ["轻松"],
            "explicit_fields": ["hard_constraints", "soft_constraints"],
        }
    )
    assert grounding.reconcile_pace(proposed, "改成特种兵", current) == proposed


def test_non_pace_removal_is_kept_when_the_model_resends_the_existing_pace() -> None:
    current = TravelRequest(soft_constraints=("摄影", "海边", "节奏：标准"))
    proposed = patch(soft_constraints=["海边", "节奏：标准"])
    assert grounding.reconcile_pace(proposed, "这次去掉摄影偏好。", current) == proposed


def test_untrusted_pace_at_capacity_cannot_leave_an_orphaned_hard_removal() -> None:
    current = TravelRequest(hard_constraints=("慢节奏", "标准", "摄影"))
    proposed = ConversationRequestPatch.model_validate(
        {
            "expected_revision": 0,
            "set": {"hard_constraints": [*(f"目的地{n}" for n in range(19)), "特种兵"]},
            "explicit_fields": ["hard_constraints"],
            "remove_hard_constraints": ["摄影"],
        }
    )
    fixed = grounding.reconcile_pace(proposed, "不要按特种兵排。", current)
    assert not fixed.remove_hard_constraints
    assert apply_request_patch(current, fixed) == (current, frozenset())
