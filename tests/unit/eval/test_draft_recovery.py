"""复用生产校验器验证初次暂存前的动作，拒绝、过期与无解都保留原提案。"""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from backend.domain.evidence import EvidenceRecord
from eval.evolve.draft_recovery import DIRECT, OFF, recover
from eval.evolve.draft_trials import sample
from eval.evolve.walk_world import development


def test_intervene_only_before_initial_staging_with_real_checks() -> None:
    trial = sample(development()[0], 1)
    first = recover(trial.draft, trial.quote, OFF)
    assert not first.accepted and first.gaps == ("visit",)
    assert first.queries == 0
    result = recover(trial.draft, trial.quote, DIRECT, budget=2)
    assert result.queries <= 2
    assert result.proposal.expected_revision == trial.draft.request.revision
    assert result.accepted and not result.gaps
    assert len(result.proposal.items) == 3
    assert any(c.code == "must_visit" and c.status == "verified" for c in result.checks)


def test_missing_route_evidence_never_approves_a_draft() -> None:
    trial = sample(development()[0], 1)
    result = recover(trial.draft, lambda *_: None, DIRECT, budget=2)
    assert not result.accepted
    assert result.proposal == trial.draft.proposal


@pytest.mark.parametrize(
    "reason", ["revoked", "changed", "expired", "conflict", "unknown", "ambiguous"]
)
def test_inapplicable_drafts_never_start_route_queries(reason: str) -> None:
    draft = sample(development()[0], 1).draft
    request = draft.request
    if reason == "revoked":
        draft = replace(draft, authorized=False)
    if reason == "changed":
        draft = replace(
            draft, request=request.model_copy(update={"revision": request.revision + 1})
        )
    if reason == "expired":
        draft = replace(draft, now=draft.now + timedelta(days=3))
    if reason == "conflict":
        draft = replace(
            draft,
            request=request.model_copy(
                update={"hard_constraints": (*request.hard_constraints, "第一天19点抵达")}
            ),
        )
    if reason == "unknown":
        draft = replace(draft, records=draft.records[:-1])
    if reason == "ambiguous":
        draft = replace(draft, records=(*draft.records, draft.records[-1]))
    result = recover(draft, lambda *_: pytest.fail("越权查路线"), DIRECT)
    assert not result.accepted and result.proposal == draft.proposal


def test_cannot_authorize_by_truthiness_or_edit_persisted_plan() -> None:
    trial = sample(development()[0], 1)
    for draft in (
        replace(trial.draft, phase="staged"),
        replace(trial.draft, phase="saved"),
        replace(trial.draft, authorized=json.loads('"false"')),
    ):
        result = recover(draft, lambda *_: pytest.fail("未获授权"), DIRECT)
        assert result.queries == 0 and not result.accepted


def test_old_route_identity_is_required_before_querying_any_other_route() -> None:
    trial = sample(development()[0], 1)
    records = tuple(
        r.model_copy(update={"entity_id": "wrong"}) if r.kind == "route" else r
        for r in trial.draft.records
    )
    result = recover(
        replace(trial.draft, records=records), lambda *_: pytest.fail("原路线错配"), DIRECT
    )
    assert not result.accepted


def test_new_route_cannot_reuse_a_different_legs_entity_id() -> None:
    trial = sample(development()[0], 1)
    old = next(r for r in trial.draft.records if r.kind == "route")

    def wrong(src: UUID, dst: UUID, departure: datetime) -> EvidenceRecord:
        rec = trial.quote(src, dst, departure)
        assert rec and isinstance(rec.value, dict)
        return rec.model_copy(
            update={"entity_id": old.entity_id, "value": dict(rec.value, route_id=old.entity_id)}
        )

    result = recover(trial.draft, wrong, DIRECT, budget=2)
    assert not result.accepted and result.proposal == trial.draft.proposal
