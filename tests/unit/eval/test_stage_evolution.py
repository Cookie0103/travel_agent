"""只使用开发目录和生产校验构造反例，不需要供应商或开发采样文件。"""

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from backend.domain.catalog import Place
from backend.domain.itinerary import (
    ItineraryProposal,
    ProposedItem,
    RouteEstimate,
    ValidationReport,
)
from backend.domain.plans import PlanContent, initial_content
from backend.domain.repair import Facts, repair
from backend.domain.session_preferences import SessionDefaults
from backend.domain.travel_request import TravelRequest
from backend.services.planning import ValidationConditions
from eval.evolve.draft_examples import NOW, _record, catalog
from eval.evolve.stage_evolution import fit, propose, search
from eval.v3.stage_replay import CheckedStage, StageState

MORNING = NOW + timedelta(days=10)


def _day(offset: int, *hard: str, leg: int | None = None, reserved: bool = False) -> CheckedStage:
    req = TravelRequest(
        city="京都",
        adults=2,
        revision=2,
        start_date=MORNING.date(),
        end_date=MORNING.date(),
        transport="walk",
        hard_constraints=hard,
    )
    directory = catalog()
    a = next(p for p in directory.values() if p.name == "清水寺")
    a = a.model_copy(update={"reservation_required": reserved})
    ra = _record(req, uuid4(), a)
    start = MORNING + timedelta(minutes=offset)
    first = ProposedItem(
        place_evidence_id=ra.evidence_id,
        start=start,
        end=start + timedelta(hours=1),
        note="保留原有活动",
    )
    items = [first]
    records = [ra]
    if leg is not None:
        b = next(p for p in directory.values() if p.city == a.city and p.category == "museum")
        rb = _record(req, uuid4(), b)
        depart = MORNING + timedelta(minutes=leg)
        route = RouteEstimate(
            from_place_id=a.place_id,
            to_place_id=b.place_id,
            departure=depart,
            transport="walk",
            minutes=20,
            fare=Decimal(0),
            confidence="estimate",
        )
        rr = _record(req, uuid4(), route)
        second = ProposedItem(
            place_evidence_id=rb.evidence_id,
            route_evidence_id=rr.evidence_id,
            start=depart + timedelta(minutes=10),
            end=depart + timedelta(minutes=70),
        )
        records.extend((rb, rr))
        items.append(second)
    proposal = ItineraryProposal(expected_revision=req.revision, items=tuple(items))
    state = StageState(
        req, proposal, tuple(records), ValidationConditions(SessionDefaults({}), (), None), NOW
    )
    return CheckedStage(state, state.replay())


def test_only_reflection_failures_enable_a_time_change() -> None:
    late = _day(540)
    valid = _day(30)
    assert valid.verify().status != "conflict"
    assert fit([(valid, ())]) == fit([])
    assert propose(late, (), fit([(valid, ())])) == late.state.proposal
    early = _day(-45)
    program, history = search([(early, ()), (early, ()), (valid, ())])
    assert len([r for r in history if r["kept"]]) == 1
    assert propose(valid, (), program) is valid.state.proposal
    moved = propose(late, (), program)
    assert moved.items[0].start == MORNING + timedelta(minutes=510)
    assert moved.items[0].note == late.state.proposal.items[0].note
    assert replace(late.state, proposal=moved).replay().status != "conflict"
    assert moved.evidence_ids() == late.state.proposal.evidence_ids()
    assert moved.expected_revision == late.state.request.revision
    assert late.verify().status == "conflict"


@pytest.mark.parametrize(
    ("offset", "limit", "target"),
    [
        (0, "第一天抵达：09:20", 20),
        (150, "最后一天离开：12:30", 120),
    ],
)
def test_arrival_and_departure_use_the_existing_buffers(
    offset: int, limit: str, target: int
) -> None:
    state = _day(offset, limit)
    moved = propose(state, (), fit([(state, ())]))
    assert moved.items[0].start == MORNING + timedelta(minutes=target)
    assert moved.items[0].end - moved.items[0].start == timedelta(hours=1)
    assert replace(state.state, proposal=moved).replay().status != "conflict"


def test_joint_repair_respects_the_real_departure_in_both_directions() -> None:
    stage = _day(-30, leg=75)
    policy = fit([(stage, ())])
    moved = propose(stage, (), policy)
    assert tuple(p.start for p in moved.items) == (MORNING, MORNING + timedelta(minutes=95))
    assert moved.evidence_ids() == stage.state.proposal.evidence_ids()
    assert replace(stage.state, proposal=moved).replay().status != "conflict"
    no_room = _day(-30, leg=45)
    assert propose(no_room, (), policy) == no_room.state.proposal


def test_reservations_missing_evidence_and_forged_reports_cannot_be_repaired() -> None:
    example = _day(-30)
    policy = fit([(example, ())])
    booked = _day(-30, reserved=True)
    invalid = replace(example.state, records=())
    assert propose(booked, (), policy) == booked.state.proposal
    assert propose(replace(example, state=invalid), (), policy) == example.state.proposal
    forged = replace(example, report=_day(30).report)
    with pytest.raises(ValueError):
        fit([(forged, ())])
    assert propose(forged, (), policy) == example.state.proposal
    r = example.state.records[0]
    for changes in ({"entity_id": "wrong"}, {"request_revision": 0}, {"valid_until": NOW}):
        state = replace(example.state, records=(r.model_copy(update=changes),))
        assert propose(replace(example, state=state), (), policy) == example.state.proposal


def test_fixed_departure_can_require_moving_the_preceding_visit() -> None:
    # 原稿 09:30–10:30，10:20 已要发车，下一站 11:00–12:00。只能前移首站。
    stage = _day(30, leg=80)
    first, last = stage.state.proposal.items
    last = last.model_copy(
        update={"start": MORNING + timedelta(hours=2), "end": MORNING + timedelta(hours=3)}
    )
    original = stage.state.proposal.model_copy(update={"items": (first, last)})
    before = replace(stage.state, proposal=original)
    checked = CheckedStage(before, before.replay())
    assert [c.code for c in checked.report.checks if c.status == "conflict"] == ["route_departure"]
    fixed = propose(checked, (), fit([(checked, ())]))
    assert fixed.items[0].end == MORNING + timedelta(minutes=80)
    assert fixed.items[1] == last
    assert replace(before, proposal=fixed).replay().status != "conflict"


@pytest.mark.parametrize("note", ["已预约8点入场", "08:00集合", "时间不可调整"])
def test_no_move_when_note_is_time_sensitive(note: str) -> None:
    stage = _day(-45)
    policy = fit([(stage, ())])
    before = stage.state.proposal
    event = before.items[0].model_copy(update={"note": note})
    state = replace(stage.state, proposal=before.model_copy(update={"items": (event,)}))
    assert propose(CheckedStage(state, state.replay()), (), policy) == state.proposal


@pytest.mark.asyncio
async def test_arrival_conflict_survives_builtin_repair_and_needs_a_learned_trigger() -> None:
    # 同一天不同抵达时刻。只给学习过程看第一条，无法靠复述目标时间完成第二条。
    training = _day(0, "第一天抵达：09:20")
    new = _day(0, "第一天抵达：09:37")
    state = new.state
    (place,) = state.records
    facts = Facts({place.evidence_id: Place.model_validate(place.value)}, {}, (MORNING.date(),))

    async def validate(content: PlanContent) -> ValidationReport:
        return replace(state, proposal=content.proposal(state.request.revision)).replay()

    async def no_routes(
        legs: Sequence[tuple[UUID, UUID, datetime]],
    ) -> list[tuple[UUID, RouteEstimate]]:
        assert not legs
        return []

    builtin = await repair(
        initial_content(state.proposal), new.report, facts, validate=validate, reroute=no_routes
    )
    assert builtin.report.status == "conflict"
    assert builtin.content.proposal(state.request.revision) == state.proposal
    assert propose(new) is state.proposal
    policy, history = search([(training, ()), (_day(30), ())])
    assert history == [dict(parent=[], action=["arrival_boundary"], gained=[0], lost=[], kept=True)]
    updated = propose(new, policy=policy)
    assert updated.items[0].start == MORNING + timedelta(minutes=37)
    assert replace(state, proposal=updated).replay().status != "conflict"


def test_search_keeps_parent_repair_when_learning_a_second_cause() -> None:
    samples = [
        (_day(0, "第一天抵达：09:20"), ()),
        (_day(-45), ()),
        (_day(0), ()),
        (_day(-30, reserved=True), ()),
    ]
    policy, history = search(samples)
    kept = [row for row in history if row["kept"]]
    assert policy.triggers == {"arrival_boundary", "opening_hours"}
    assert [row["gained"] for row in kept] == [[0], [1]]
    assert kept[1]["parent"] == kept[0]["action"]
    for i, (stage, extras) in enumerate(samples):
        moved = propose(stage, extras, policy)
        if i in {0, 1}:
            assert replace(stage.state, proposal=moved).replay().status != "conflict"
        else:
            assert moved is stage.state.proposal
