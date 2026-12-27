import json
from pathlib import Path
from typing import Any

import pytest

from eval.v3.business_suite import file_hash
from scripts.devtools.rsi_pairs import audit, compare, counts, validate, verify_source
from scripts.devtools.rsi_replay import PROBES, replay


def test_same_six_successes_can_have_different_stability() -> None:
    mixed = {"a": 2, "b": 2, "c": 2}
    polarized = {"a": 3, "b": 3, "c": 0}
    assert counts(mixed)["pass_at_1"] == counts(polarized)["pass_at_1"] == 6 / 9
    assert counts(mixed)["pass_power_3"] == 0
    assert counts(polarized)["pass_power_3"] == 2 / 3
    assert counts(polarized)["by_wins"] == [1, 0, 0, 2]
    diff = compare(mixed, polarized)
    assert diff["became_stable"] == ["a", "b"]
    assert diff["lost_stability"] == []
    assert diff["pass_at_1_leave_one_out_pp"] == [-16.7, 33.3]
    with pytest.raises(ValueError):
        compare(mixed, {"a": 3, "b": 3, "d": 0})


@pytest.mark.parametrize(
    "change",
    [
        {"success": 1},
        {"repeat": True},
        {"repeat": 1},
        {"arm": "other"},
        {"case_id": "extra"},
        {"success": None},
    ],
)
def test_invalid_or_unmatched_trial_fails_closed(change: dict[str, Any]) -> None:
    records = [
        dict(case_id="x", arm=arm, repeat=i, success=True, first_pass=True)
        for arm in ("on", "off")
        for i in range(1, 4)
    ]
    records[-1].update(change)
    with pytest.raises(ValueError):
        validate(records, {"on", "off"}, 1, set())


def test_recompute_frozen_evidence_including_exclusions_and_no_history() -> None:
    reports = audit()
    assert sum(r["logged"] for r in reports.values()) == 660
    assert reports["P-335"]["excluded"] == ["biz-edit-017"]
    assert reports["P-335"]["arms"]["pre-rsi"]["sessions"] == 105
    assert reports["P-339"]["arms"]["legacy"]["success"] == 31
    assert reports["P-339"]["arms"]["on"]["stable"] == 6
    assert set(reports["P-343"]["comparisons"]) == {"a", "b", "off"}
    assert set(reports["P-344"]["comparisons"]) == {"off"}
    assert reports["P-344"]["comparisons"]["off"]["became_stable"] == ["va-mem-03-b"]
    assert reports["P-344"]["arms"]["on"]["pass_power_3"] == 2 / 3
    assert reports["P-344"]["arms"]["on"]["pass_at_1"] == 6 / 9

    assert reports["P-343"]["comparisons"]["b"]["kind"] == "historical_descriptive_only"
    assert reports["P-344"]["comparisons"]["off"]["kind"] == "same_revision_ablation"
    assert reports["P-344"]["prospectively_selected"] is False
    assert reports["P-344"]["population"] == "validation"


def test_source_requires_both_digest_and_trial_identity(tmp_path: Path) -> None:
    p = tmp_path / "trials.jsonl"
    p.write_text(
        '{"case_id":"a","arm":"on","repeat":1,"success":true,"first_pass":false}\n',
        encoding="utf-8",
    )
    row = dict(case_id="a", arm="on", repeat=1, success=True, first_pass=False)
    verify_source(p, file_hash(p), [row])
    with pytest.raises(ValueError, match="耗时"):
        verify_source(p, file_hash(p), [dict(row, turn_s=[1.1])])
    with pytest.raises(ValueError, match="摘要"):
        verify_source(p, "0" * 64, [row])
    with pytest.raises(ValueError, match="原始试次"):
        verify_source(p, file_hash(p), [dict(row, repeat=2)])


def test_field_replay_controls_require_no_guessing() -> None:
    assert replay("baseline")["outcomes"] == dict.fromkeys(PROBES, "abstain")
    for mode in ("intake", "party"):
        results = replay(mode)["outcomes"]
        assert results["none"] == results["age"] == "correct"
        assert all(
            results[k] == "abstain" for k, (_, expected) in PROBES.items() if expected is None
        )


@pytest.mark.parametrize(
    ("before", "after", "both"),
    [
        ((1, 1), (2, 2), False),
        ((2, 2), (3, 1), False),
        ((1, 2), (2, 3), True),
        ((3, 3), (3, 3), False),
    ],
)
def test_both_metrics_must_improve(
    before: tuple[int, int], after: tuple[int, int], both: bool
) -> None:
    result = compare({"a": before[0], "b": before[1]}, {"a": after[0], "b": after[1]})
    assert result["both_improved"] is both


def test_action_evidence_is_matched_to_the_changed_session() -> None:
    reports = audit()
    assert reports["P-340"]["comparisons"]["off"]["both_improved"] is False
    assert reports["P-341"]["comparisons"]["off"]["both_improved"] is True
    assert reports["P-341"]["actions"]["gained_with_action"] == 2
    assert reports["P-341"]["actions"]["newly_stable_with_action"] == ["rf-mem-03-a"]
    assert reports["P-341"]["prospectively_selected"] is False
    assert reports["P-344"]["comparisons"]["off"]["both_improved"] is True
    assert reports["P-344"]["actions"]["gained_with_action"] == 0
    assert reports["P-344"]["actions"]["newly_stable_with_action"] == []
    assert reports["P-339"]["actions"]["lost_with_action"] == 4
    assert reports["P-339"]["actions"]["newly_stable_with_action"] == []
    assert "actions" not in reports["P-335"]


def test_ablations_use_the_original_program_and_keep_controls() -> None:
    from scripts.devtools.rsi_visit_ablation import FROZEN, experiment

    data = experiment()
    assert data == json.loads(FROZEN.with_name("visit-ablation.json").read_text(encoding="utf-8"))
    assert data["full"]["passed"] == data["probes"] == 27
    assert data["background"] == data["full"]["background_passed"] == 211
    assert len(data["ablations"]) == 6
    assert data["ablations"]["rank"]["lost"] == {"omission": 3, "pace": 3}
    assert data["ablations"]["deferred"]["lost"] == {"defer": 3}


def test_one_action_cannot_explain_two_changed_sessions() -> None:
    from scripts.devtools.rsi_actions import matched

    rows = [
        dict(arm=a, case_id="x", repeat=i, success=a == "on" or i == 3)
        for a in ("off", "on")
        for i in (1, 2, 3)
    ]
    proof = dict(source_sha256="same", executed=[["x", 1, "party_recovery"]])
    report = dict(
        source_sha256="same",
        intervention=dict(
            executed_sessions=1,
            gained_vs_off=1,
            lost_vs_off=0,
            action_sessions=dict(party_recovery=dict(executed=1, gained=1, lost=0)),
        ),
        incremental=dict(blocks=[]),
    )
    with pytest.raises(ValueError, match="未登记"):
        matched(rows, proof, report, {})
    versions = {"party": "changed"}
    assert matched(rows, proof, report, versions)["newly_stable_with_action"] == []
    with pytest.raises(ValueError, match="统计不符"):
        matched(rows, dict(proof, executed=[["x", 3, "party_recovery"]]), report, versions)


def test_missing_second_action_in_same_session_is_detected() -> None:
    from scripts.devtools.rsi_actions import matched

    rows = [
        dict(arm=a, case_id="x", repeat=i, success=True) for a in ("off", "on") for i in (1, 2, 3)
    ]
    proof = dict(
        source_sha256="same", executed=[["x", 1, "followup_shown"], ["x", 1, "receipt_only"]]
    )
    stats = dict(executed=1, gained=0, lost=0)
    report = dict(
        source_sha256="same",
        intervention=dict(
            executed_sessions=1,
            gained_vs_off=0,
            lost_vs_off=0,
            action_sessions=dict(followup_shown=stats, receipt_only=stats),
        ),
        incremental=dict(blocks=[]),
    )
    versions = {"dispatch": "changed"}
    matched(rows, proof, report, versions)
    partial = dict(proof, executed=[["x", 1, "followup_shown"]])
    with pytest.raises(ValueError, match="动作.*不符"):
        matched(rows, partial, report, versions)
