"""展示对象和同行者必须分开。只补明确且全团一致的年龄信息。"""

import json
from datetime import date

import pytest

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.party_clause import party_statement
from backend.tools.party_recovery import recover_party
from eval.evolve import party, party_scope
from eval.evolve.party_scope import experiment, fit
from eval.evolve.policy import ARCHIVE, policy
from eval.v3.phase2_split import Split

DAY = date(2026, 10, 1)
PATCH = ConversationRequestPatch.model_validate(dict(expected_revision=0, set=dict(adults=3)))
TEXT = "11月26日，三位成人没有小朋友，清水寺必须去，地铁、慢节奏。就按这个排给他们看。"


def test_scoped_search_finds_a_new_action_without_rescoring_the_past() -> None:
    baseline = policy()
    candidate, report = experiment()
    assert report["base_combinations"] == 16 and report["evaluated"] == 32
    assert not report["fallback"] and not report["approved_for_production"]
    for split in ("reflection", "validation"):
        result = report[split]
        assert isinstance(result, dict)
        assert result["gained"] >= 2 and result["lost"] == result["wrong"] == 0
        assert result["unreachable_before"] > result["still_missed"]
        assert result["constructed_gains"] == result["gained"] == 3
        assert result["gained_families"] == 3
        assert result["existing_gains"] == 0
    assert json.loads(ARCHIVE.with_name("party-scope.json").read_bytes()) == report
    assert baseline.dispatch and baseline.dispatch.party is None
    assert candidate.dispatch and candidate.dispatch.party and candidate.dispatch.party.audience
    assert candidate.model_copy(update={"dispatch": baseline.dispatch}) == baseline
    dsn = "postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32
    with pytest.raises(ValueError):
        candidate.authorize(evaluation=False, dsn=dsn)
    with pytest.raises(ValueError):
        candidate.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent")
    with pytest.raises(ValueError):
        candidate.model_copy(update={"repair_intent": False}).authorize(evaluation=True, dsn=dsn)
    assert not fit(party.examples())[0].audience


@pytest.mark.parametrize("failure", ["wrong_write", "one_family"])
def test_validation_failure_reverts_the_whole_candidate(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    rows = party_scope._rows

    def with_conflict(split: Split) -> list[party.Example]:
        data = rows(split)
        if split == "validation":
            if failure == "one_family":
                return [party.Example("same", row.text, row.expected) for row in data]
            data.append(party.Example("conflict", "二位成人无小孩。请安排给他们看。", None))
        return data

    monkeypatch.setattr(party_scope, "_rows", with_conflict)
    candidate, report = experiment()
    result = report["validation"]
    assert isinstance(result, dict)
    assert result["gained"] == 3
    if failure == "wrong_write":
        assert result["wrong"] == 1
    else:
        assert result["gained_families"] == 1
    assert report["fallback"] and candidate == policy()


def test_role_only_change_explains_the_coverage_gap() -> None:
    scoped = party_statement(TEXT, TravelRequest(), PATCH)
    assert scoped.endswith("慢节奏")
    trials = party.search(party.examples())
    for text, expected in ((TEXT, 0), (scoped, 4), (TEXT.replace("给他们看", "给我看"), 4)):
        assert (
            sum(
                recover_party(
                    PATCH, text, TravelRequest(), trial.actions, today=DAY, stage=trial.stage
                )[1]
                is not None
                for trial in trials
            )
            == expected
        )


@pytest.mark.parametrize(
    "text",
    [
        "他们说三位成人没有小朋友。就按这个排给他们看。",
        "三位成人没有小朋友？就按这个排给他们看。",
        "三位成人没有小朋友，另带一个婴儿。就按这个排给他们看。",
        "两位成人没有小朋友。按以上要求安排给他们看。",
        "三位成人没有小朋友，第一间房。就按这个排给他们看。",
        "三位成人没有小朋友，另有学生必须去。就按这个排给他们看。",
        "三位成人没有小朋友，幼儿必须去。就按这个排给他们看。",
        "三位成人没有小朋友，孩子已经7岁了。就按这个排给他们看。",
        "三位成人没有小朋友。前面作废。就按这个排给他们看。",
        "三位成人没有小朋友。请把行程给他们看。再加一个孩子。",
        "三位成人没有小朋友。给他们订房。",
        "三位成人没带小孩吗？请安排给她们看。",
    ],
)
def test_scope_never_discards_conflicting_context(text: str) -> None:
    assert party_statement(text, TravelRequest(), PATCH) == text


def test_existing_state_and_actor_have_priority() -> None:
    for current in (
        TravelRequest(child_ages=(8,)),
        TravelRequest(adults=4),
        TravelRequest(revision=1),
        TravelRequest(soft_constraints=("需要儿童床",)),
    ):
        assert party_statement(TEXT, current, PATCH) == TEXT
    for ages in ([4], []):
        supplied = ConversationRequestPatch.model_validate(
            dict(expected_revision=0, set=dict(adults=3, child_ages=ages))
        )
        assert party_statement(TEXT, TravelRequest(), supplied) == TEXT
