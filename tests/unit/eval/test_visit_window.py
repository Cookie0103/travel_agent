"""调整备选参观前的活动必须另有授权，并重新估路。"""

from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from backend.domain.evidence import EvidenceRecord
from eval.evolve.draft_recovery import DIRECT, recover
from eval.evolve.visit_window import Window, extend
from eval.rules.scenarios import FIRST, _when
from scripts.devtools.rsi_routes import _samples


def test_leaving_buffer_excludes_delaying_the_visit() -> None:
    t = _samples(5003, True)[0]
    d = t.draft
    later = d.slots[1].model_copy(update=dict(start=_when(FIRST, 1021), end=_when(FIRST, 1066)))
    assert not recover(replace(d, slots=(later,)), t.quote, DIRECT).accepted


def test_third_quote_uses_new_time_and_preserves_both_visits() -> None:
    t = _samples(5003, True)[0]
    d = t.draft
    calls = []

    def query(src: UUID, dst: UUID, when: datetime) -> EvidenceRecord | None:
        calls.append((src, dst, when))
        return t.quote(src, dst, when)

    before, after = extend(d, query, window=Window(d, 16))
    assert not before.accepted and after.accepted
    assert len(calls) == after.queries == 3 and before.queries == 2
    first, last = d.proposal.items
    a, b, c = after.proposal.items
    assert a == first and b == last.model_copy(
        update=dict(start=last.start - timedelta(minutes=16), end=last.end - timedelta(minutes=16))
    )
    assert c.start == _when(FIRST, 1005) and c.end == _when(FIRST, 1050)
    assert c.place_evidence_id == d.slots[1].place_evidence_id
    assert calls[-1] == (b.place_evidence_id, c.place_evidence_id, b.end)
    assert (b.place_evidence_id, c.place_evidence_id, last.end) in calls


def test_fail_closed_without_a_fitting_authorized_window() -> None:
    trial = _samples(5003, True)[0]
    d = trial.draft
    for w in [
        None,
        Window(d, 15),
        Window(d, 0),
        Window(d, 31),
        Window(replace(d, phase="saved"), 30),
    ]:
        a, b = extend(d, trial.quote, window=w)
        assert a is b and not b.accepted
    for draft in [replace(d, authorized=False), replace(d, phase="staged")]:
        a, b = extend(draft, trial.quote, window=Window(draft, 30))
        assert a is b and not b.accepted and not b.queries


@pytest.mark.parametrize(
    "field,value",
    [
        ("fare", "100"),
        ("from_place_id", "other"),
        ("minutes", 90),
        ("departure", "2026-11-03T16:30:00+09:00"),
    ],
)
def test_new_quote_must_cover_the_new_departure(field: str, value: object) -> None:
    t = _samples(5003, True)[0]

    def wrong(src: UUID, dst: UUID, when: datetime) -> EvidenceRecord:
        r = t.quote(src, dst, when)
        assert r and isinstance(r.value, dict)
        if when == _when(FIRST, 974):
            return r.model_copy(update={"value": {**r.value, field: value}})
        return r

    a, b = extend(t.draft, wrong, window=Window(t.draft, 30))
    assert b.proposal == a.proposal and not b.accepted and b.queries == 3


def test_fixed_branch_only_spends_more_after_failure_and_matches_two_action_union() -> None:
    from eval.evolve.route_choice import bucket
    from scripts.devtools.rsi_route_feedback import branches
    from scripts.devtools.rsi_routes import _run

    for seed in range(5000, 5006):
        for t in _samples(seed, True):
            key = bucket(t.draft)
            assert key is not None
            for via in (False, True):
                observed = branches(t, (key,) if via else ())
                first = _run(t, via)
                assert observed["previous"] == first
                if first[0]:
                    assert observed["fixed"] == observed["flexible"] == first
                else:
                    done, extra = _run(t, not via)
                    assert observed["fixed"] == (done, first[1] + extra)
                if via:
                    assert observed["flexible"] == first
