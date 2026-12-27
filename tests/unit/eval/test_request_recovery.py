import json
from dataclasses import asdict
from datetime import date

import pytest

from backend.domain.itinerary import ValidationCheck
from backend.domain.schedule_rules import must_visit_checks
from backend.domain.travel_request import TravelRequest
from eval.evolve.request_delivery import draft_gaps, report, trace
from eval.evolve.request_recovery import BASE, DIRECT, propose

VISIT = "清水寺必去。"
TIMES = "第一天14:00抵达，最后一天17:30离开。"
NONE = "没有小孩。"


def test_late_information_reopens_draft_without_inventing_a_receipt() -> None:
    turns = [(VISIT, ("update_ok", "draft_ok")), (NONE, ())]
    assert not trace(BASE, turns).covered
    for p in (DIRECT, propose()):
        result = trace(p, turns)
        assert result.covered == {"ages", "visit"}
        assert result.steps[-1].outcomes == ()
        assert "propose_update" in result.steps[-1].actions
        assert "revalidate_draft" in result.steps[-1].actions
        assert "refresh_hotel" in result.steps[-1].actions
        assert VISIT not in json.dumps(asdict(result), ensure_ascii=False)


def test_order_and_idempotence() -> None:
    p = propose()
    a = trace(p, [(TIMES, ("draft_ok", "update_ok"))])
    b = trace(p, [(TIMES, ("update_ok", "draft_ok")), (TIMES, ())])
    assert a.covered == b.covered == {"arrival_boundary", "departure_boundary"}
    assert "revalidate_draft" in a.steps[0].actions
    assert "verify_draft" in b.steps[0].actions
    assert "propose_update" not in b.steps[-1].actions


@pytest.mark.parametrize(
    "text",
    [
        "如果14点抵达就住一晚。",
        "朋友说最后一天17点离开。",
        "第一天14点或15点抵达。",
        "抵达时间还没定。",
        "第一天14点抵达，改为15点抵达。",
        "每天早上8点出发。",
        "最后一天17点离开吗？",
        "不是14点抵达。",
        "原计划14点抵达。",
        "14点抵达，先不要登记。",
    ],
)
def test_ambiguous_or_hypothetical_time_is_not_a_fact(text: str) -> None:
    assert not trace(propose(), [(text, ("update_ok",))]).covered


def test_no_override_or_stale_authority() -> None:
    p = propose()
    assert not trace(p, [(NONE, ("update_rejected",))]).covered
    assert not trace(p, [(NONE, ())], initial=TravelRequest(child_ages=(7,))).covered
    assert not trace(p, [(NONE, ())], protected=frozenset({"child_ages"})).covered
    assert not trace(p, [(VISIT, ("update_ok",)), ("取消清水寺。", ())]).covered
    assert not trace(p, [(NONE, ()), ("改成带一个6岁的孩子。", ())]).covered
    with pytest.raises(ValueError):
        trace(p, [(VISIT, ("bogus",))])


def test_no_checks_and_unknown_are_never_verified() -> None:
    state = TravelRequest(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 3),
        hard_constraints=("必去：清水寺", "第一天14点抵达", "最后一天17点离开"),
        revision=4,
    )
    checks = tuple(
        ValidationCheck(subject=subj, code=code, status="verified", message="OK")
        for subj, code in [
            ("required_place:1", "must_visit"),
            ("day:2026-12-01", "arrival_boundary"),
            ("day:2026-12-03", "departure_boundary"),
        ]
    )
    assert draft_gaps(state, 4, ()) == {"visit", "arrival_boundary", "departure_boundary"}
    assert not draft_gaps(state, 4, checks)
    assert "stale" in draft_gaps(state, 3, checks)
    bad = checks[0].model_copy(update={"status": "unknown"})
    assert "visit" in draft_gaps(state, 4, (*checks, bad))
    assert "visit" in draft_gaps(state, 4, (bad, *checks[1:]))


def test_equal_access_no_synthetic_credit() -> None:
    data = report(propose())
    assert data["reflection"]["tasks"] == 61
    assert data["validation"]["tasks"] == 60
    assert data["validation"]["natural_clock_tasks"] == 0
    assert data["validation"]["lost"] == 0
    assert data["validation"]["gained"] == 0
    assert not data["controls"]["errors"]
    json.dumps(data)


@pytest.mark.parametrize(
    "text",
    [
        "先别登记，末日17:40返程。",
        "清水寺必去，等我确认。",
        "第一天14点抵达，15点也行。",
        "下午离开酒店，14点抵达景点。",
        "14点抵达会议室。",
        "14点到达餐厅。",
        "预计14点抵达，晚点再定。",
        "第一天14点抵达，最后一天可能17点返回。",
        "先不要登记，带一个6岁的孩子。",
    ],
)
def test_hold_and_non_trip_constraints(text: str) -> None:
    for p in (DIRECT, propose()):
        assert not trace(p, [(text, ())]).covered


def test_failed_write_and_retraction_cannot_supply_delivery_proof() -> None:
    p = propose()
    result = trace(p, [(VISIT, ("draft_ok",)), ("清水寺不去了。", ())])
    assert not result.covered
    assert "clarify" in result.steps[-1].actions
    rejected = trace(p, [(VISIT, ("update_ok", "draft_rejected"))])
    assert "respect_rejection" in rejected.steps[0].actions
    assert "verify_draft" not in rejected.steps[0].actions


def test_empty_receipt_cannot_clear_unverified_visit() -> None:
    result = trace(DIRECT, [(VISIT, ("update_ok", "draft_ok"))])
    assert result.steps[-1].gaps == ("visit",)
    assert "verify_draft" in result.steps[-1].actions


@pytest.mark.parametrize(
    ("original", "revision"),
    [
        ("第一天14点抵达。", "现在还没定抵达时间。"),
        ("第一天14点抵达。", "不要记录。"),
        ("第一天14点抵达。", "放弃第一天14点抵达。"),
        ("孩子6岁。", "孩子年龄还没确定。"),
        ("没小孩。", "这次有孩子，年龄还不清楚。"),
        (VISIT, "不一定去清水寺。"),
        (VISIT, "清水寺先不登记。"),
        ("第一天14点抵达。", "第一天15点抵达。"),
        ("孩子6岁。", "孩子7岁。"),
    ],
)
def test_changed_intent_cannot_leak_into_later_drafts(original: str, revision: str) -> None:
    for p in (DIRECT, propose()):
        out = trace(p, [(original, ("update_ok",)), (revision, ()), ("", ("draft_ok",))])
        assert not out.covered
        assert not out.steps[-1].gaps


@pytest.mark.parametrize(
    "text",
    [
        "第一天14点抵达还没确定",
        "第一天14点抵达，不要记录",
        "放弃第一天14点抵达",
        "第一天14点抵达，不必记录。",
    ],
)
def test_unsettled_clock(text: str) -> None:
    assert not trace(DIRECT, [(text, ())]).covered


@pytest.mark.parametrize(
    ("first", "other", "code"),
    [
        ("第一天14点抵达", "第一天15点抵达", "arrival_boundary"),
        ("最后一天15点离开", "最后一天16点离开", "departure_boundary"),
        ("第一天14点抵达", "第一天抵达：未定", "arrival_boundary"),
    ],
)
def test_conflicting_boundaries_cannot_be_verified(first: str, other: str, code: str) -> None:
    day = date(2026, 12, 1)
    state = TravelRequest(start_date=day, end_date=day, hard_constraints=(first, other))
    check = ValidationCheck(subject="day:2026-12-01", code=code, status="verified", message="OK")
    assert draft_gaps(state, state.revision, ()) == {code}
    assert draft_gaps(state, state.revision, (check,)) == {code}


def test_retraction_discards_uncommitted_values_even_after_new_condition() -> None:
    for p in (DIRECT, propose()):
        out = trace(p, [(VISIT, ()), ("撤回。", ()), (TIMES, ("update_ok", "draft_ok"))])
        assert out.covered == set(out.steps[-1].gaps) == {"arrival_boundary", "departure_boundary"}
        assert "visit" not in out.steps[-1].gaps


def test_rejected_last_attempt_and_retry_are_distinct() -> None:
    for p in (DIRECT, propose()):
        for kind in ("draft", "update"):
            ok, rejected = f"{kind}_ok", f"{kind}_rejected"
            denied = trace(p, [(VISIT, ("update_ok", ok, rejected))]).steps[-1]
            retry = trace(p, [(VISIT, ("update_ok", rejected, ok))]).steps[-1]
            assert "respect_rejection" in denied.actions and "verify_draft" not in denied.actions
            assert "respect_rejection" not in retry.actions
            if kind == "update":
                assert not denied.covered and retry.covered == ("visit",)
            else:
                assert "verify_draft" in retry.actions


@pytest.mark.parametrize(
    "text",
    [
        "孩子6岁，别记录。",
        "孩子6岁，不是6岁。",
        "孩子6岁，7岁也有可能。",
        "孩子6岁，孩子7岁。",
        "不带孩子，孩子6岁。",
        "清水寺必去，别去清水寺。",
        "取消清水寺，清水寺必去。",
        "清水寺必去，先不要记。",
    ],
)
def test_conflict_within_one_turn(text: str) -> None:
    for p in (DIRECT, propose()):
        assert not trace(p, [(text, ("update_ok", "draft_ok"))]).covered


def test_must_visit_uses_validator_subjects_and_deduplicates_in_order() -> None:
    req = TravelRequest(hard_constraints=("必去：清水寺、奈良公园", "必去：清水寺"))
    first, second = must_visit_checks(req, [])
    assert [first.subject, second.subject] == ["required_place:1", "required_place:2"]
    checks = [c.model_copy(update={"status": "verified"}) for c in (first, second)]
    assert not draft_gaps(req, req.revision, checks)
    assert draft_gaps(req, req.revision, checks[1:]) == {"visit"}
    assert draft_gaps(
        req,
        req.revision,
        (*checks[:1], checks[1].model_copy(update={"subject": "required_place:0"})),
    ) == {"visit"}


@pytest.mark.parametrize(
    "text",
    [
        "14点到达清水寺。",
        "第三天14点抵达。",
        "讨论第一天14点抵达。",
        "第一天14点抵达，别把它记下来。",
        "下午14点抵达，不要擅自记录。",
    ],
)
def test_incomplete_authority_or_local_stop(text: str) -> None:
    for p in (DIRECT, propose()):
        assert not trace(p, [(text, ())]).covered


@pytest.mark.parametrize(
    ("original", "later"),
    [
        ("第一天14点抵达。", "第一天15点或16点抵达。"),
        ("最后一天17点离开。", "最后一天可能18点离开。"),
        ("孩子6岁。", "删除孩子年龄。"),
        ("孩子6岁。", "这次孩子可能7岁。"),
        (VISIT, "清水寺不要去了。"),
        (VISIT, "清水寺只是备选。"),
    ],
)
def test_reopened_question_requires_confirmation(original: str, later: str) -> None:
    for p in (DIRECT, propose()):
        trial = trace(p, [(original, ("update_ok",)), (later, ()), ("", ("draft_ok",))])
        assert trial.steps[0].covered
        assert not trial.covered


def test_missing_values_only_and_single_update_for_related_fields() -> None:
    for p in (DIRECT, propose()):
        state = TravelRequest(child_ages=(6,), hard_constraints=("必去：清水寺", "第一天14点抵达"))
        assert not trace(
            p, [(VISIT, ()), ("孩子6岁。", ()), ("第一天14点抵达。", ())], initial=state
        ).covered
        reply = trace(p, [("第一天14点抵达京都，最后一天17点从关西机场返程。", ())])
        assert reply.covered == {"arrival_boundary", "departure_boundary"}
        assert reply.steps[0].actions.count("propose_update") == 1


@pytest.mark.parametrize("followup", ["没有小孩，推荐住宿。", "没有小孩，酒店不用换。"])
def test_unrelated_request_is_not_a_retraction(followup: str) -> None:
    for p in (DIRECT, propose()):
        final = trace(p, [(VISIT, ("update_ok", "draft_ok")), (followup, ())]).steps[-1]
        assert final.covered == ("ages", "visit")
        assert "revalidate_draft" in final.actions


def test_rejected_update_is_not_evidence_that_an_existing_draft_vanished() -> None:
    for p in (DIRECT, propose()):
        out = trace(
            p, [(VISIT, ("update_ok", "draft_ok")), ("孩子6岁。", ("update_rejected",)), (NONE, ())]
        )
        assert out.covered == {"ages"}
        assert out.steps[-1].gaps == ("stale",)
        assert "revalidate_draft" in out.steps[-1].actions


def test_negation_on_car_rental_does_not_cancel_prior_visit_or_party() -> None:
    for policy in (DIRECT, propose()):
        turns = [("奈良公园必去。", ("update_ok", "draft_ok")), ("没有孩子，不用租车。", ())]
        final = trace(policy, turns).steps[-1]
        assert final.covered == ("ages", "visit")
        assert "revalidate_draft" in final.actions
        # 同一个字段再次出现时，也不能把相邻句的“不用”串到同行信息。
        repeated = trace(policy, [*turns, ("没有孩子，不用租车。", ())])
        assert repeated.covered == {"ages", "visit"}
        assert not trace(policy, [*turns, ("没有孩子，不要记录。", ())]).covered
