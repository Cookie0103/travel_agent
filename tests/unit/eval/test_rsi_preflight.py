import json
from pathlib import Path

import pytest

from eval.core.guard import refuse_retired_rsi
from eval.evolve.request_recovery import BASE, RULE, preview, propose
from scripts.devtools.rsi_preflight import (
    blockers,
    delta,
    inspect_development,
    opportunity,
    required,
)


def test_only_both_unrounded_gains_clear_target() -> None:
    assert required(30) == (7, 3)
    a = {str(i): 0 for i in range(30)}
    b = a | {"1": 3, "2": 3, "3": 1}
    assert not delta(a, b)["meets_both"]
    assert delta(a, b | {"3": 3})["meets_both"]
    assert not delta(b, a)["meets_both"]
    with pytest.raises(ValueError):
        delta(a, {"1": 3})
    with pytest.raises(ValueError):
        delta(a, a | {"1": 4})


def test_potential_stability_needs_all_failed_repeats_and_all_checks() -> None:
    failed = {("a", 1): {"ages"}, ("a", 2): {"ages", "visit"}, ("b", 1): set()}
    covered = {("a", 1): {"ages", "visit"}, ("a", 2): {"ages"}, ("b", 1): {"visit"}}
    assert opportunity(failed, covered) == (1, 0)
    covered["a", 2].add("visit")
    assert opportunity(failed, covered) == (2, 1)


def test_one_write_and_whole_request_credit() -> None:
    policy = propose()
    text = "带一个6岁的孩子，奈良公园必去。"
    assert preview(BASE, text) == (None, ())
    assert preview(RULE, text) == (None, ("必去：奈良公园",))
    assert preview(policy, text) == ((6,), ("必去：奈良公园",))
    assert preview(policy, "如果带一个6岁的孩子，奈良公园必去。") == (None, ())
    assert preview(policy, "带一个6岁的孩子，另一个孩子年龄未知。") == (None, ())


def test_no_synthetic_credit_in_development() -> None:
    result = inspect_development(propose())
    assert result["tasks"] == 60
    assert result["sources"] == 26
    assert result["turns"] == 214
    assert result["regressions"] == 0
    assert result["extra_sources"] == 0
    assert result["rule"] == 7 and result["previous"] == 8
    assert result["direct"] == result["rsi"] == 10


def test_old_paired_experiments_are_report_only() -> None:
    with pytest.raises(SystemExit, match="已退役"):
        refuse_retired_rsi(True)
    refuse_retired_rsi(False)


def test_support_one_role_with_a_trip_date_without_guessing() -> None:
    policy = propose()
    assert preview(policy, "12月4日到6日带7岁的孩子去京都，清水寺必去。") == (
        (7,),
        ("必去：清水寺",),
    )
    assert preview(policy, "孩子年龄是5岁。") == ((5,), ())
    for unsafe in (
        "如果带一个6岁的孩子去大阪。",
        "带7岁的孩子去看病的例子。",
        "上次带5岁的孩子去奈良。",
        "带7岁孩子去不去还没定。",
        "带7岁的孩子去大阪，另一家也来。",
        "带2个孩子，一个4岁，另一个没定。",
        "第一组带7岁的孩子去东京。",
        "儿童6岁以下免费。",
        "孩子6岁，另有小朋友。",
        "带18岁的孩子去札幌。",
        "带7岁的孩子去大阪，改成不带了。",
        "带7岁的孩子去东京，先不登记。",
        "带7岁的孩子去东京，年龄填错了。",
        "看情况，带7岁的孩子去东京。",
    ):
        assert preview(policy, unsafe)[0] is None


@pytest.mark.parametrize(
    "text",
    [
        "孩子6岁，改成不带了。",
        "孩子6岁，先不登记。",
        "看情况，孩子6岁。",
        "带7岁的孩子，年龄填错了。",
        "已经不带了，孩子6岁。",
        "孩子5岁，这个年龄说错了。",
    ],
)
def test_no_age_when_user_defers_or_corrects(text: str) -> None:
    assert preview(propose(), text) == (None, ())


def test_whole_session_increment_and_regression_are_not_netted() -> None:
    from scripts.devtools.rsi_preflight import compare_opportunity

    failed = {("a", 1): {"ages"}, ("a", 2): {"ages", "unrelated"}, ("b", 3): {"visit"}}
    rule = {("a", 1): {"ages"}}
    child = {("a", 2): {"ages"}, ("b", 3): {"visit"}}
    result = compare_opportunity(failed, rule, child)
    assert result["extra"] == (1, 1)
    assert result["lost"] == (1, 0)


def test_review_requires_increment_in_both_splits_and_real_opportunities() -> None:
    from scripts.devtools.rsi_preflight import screen

    stats = dict(extra_sources=2, wrong=0, regressions=0, negative_errors=0)
    dev = dict(reflection=stats, validation=stats)
    trial = dict(
        journeys=14,
        perfect_two_field_repair=(3, 1),
        lost=(0, 0),
        extra=(1, 1),
        rsi_opportunities=(3, 1),
    )
    history = {f"P-{n}": trial for n in (337, 338, 339)}
    assert not screen(dev, history)
    assert "scope_cannot_reach_target_with_other_failures_fixed" in screen(
        dev,
        history
        | {"P-339": trial | dict(perfect_two_field_repair=(3, 0), rsi_opportunities=(3, 0))},
    )
    assert screen({}, history)
    assert screen(dev, {})
    assert screen(dev, {"P-337": trial})
    assert screen(dev, {k: dict(v, extra=(0, 0)) for k, v in history.items()})
    for update in (
        dict(lost=(1, 0)),
        dict(rsi_opportunities=(2, 1)),
        dict(rsi_opportunities=(3, 0)),
    ):
        assert screen(dev, history | {"P-339": trial | update})
    for change in (
        dict(extra_sources=1),
        dict(negative_errors=1),
        dict(wrong=1),
        dict(regressions=1),
    ):
        assert screen(dev | dict(validation=stats | change), history)


def test_update_evidence_excludes_background_and_rejects_unmatched_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.devtools.rsi_actions import update_turns
    from scripts.live import session_report

    directory = tmp_path / "sample-paired"
    (directory / "off").mkdir(parents=True)
    transcript = directory / "off" / "test.txt"
    transcript.write_text(
        "## 第1轮\n用户：甲\n助手：好\n## 第2轮\n用户：乙\n助手：好", encoding="utf-8"
    )
    row = dict(
        arm="off",
        case_id="test",
        repeat=1,
        status="passed",
        trace_id="t",
        transcript_path="test.txt",
        turns=[{}, {}],
        tools={"started": ["update_travel_request"]},
    )
    owners = {"a": "t", "b": "t"}
    monkeypatch.setattr(session_report, "model_receipts", lambda *_: owners)
    events = [
        dict(run="a", ev="worker_start"),
        dict(run="background", ev="worker_start"),
        dict(run="background", ev="tool_start", name="update_travel_request"),
        dict(run="b", ev="worker_start"),
        dict(run="b", ev="tool_start", name="update_travel_request"),
        dict(run="b", ev="tool_start", name="update_travel_request"),
    ]
    log = tmp_path / "sample-live.log"
    log.write_text(
        "".join("TRACE " + json.dumps(e) + "\n" for e in events) + "TRIAL 1 off test 1 passed\n",
        encoding="utf-8",
    )
    assert update_turns(directory, [row]) == {("test", 1): ["乙"]}
    owners["a"] = "another"
    with pytest.raises(ValueError, match="不一致"):
        update_turns(directory, [row])
    owners["a"] = "t"
    transcript.write_text("## 第1轮\n用户：甲\n助手：好", encoding="utf-8")
    with pytest.raises(ValueError, match="不完整"):
        update_turns(directory, [row])


def failed_with_age() -> dict[str, object]:
    return dict(
        checks=[dict(tier="hard", outcome="fail", id="child-ages")],
        flags=dict(false_claim=False, tool_ok=True, memory_ok=True, abandoned=False),
        turns=[dict(status="completed", error_code=None, answer="OK", abandoned=False)],
        memory_layers={"L3": True},
        step_unavailable=None,
        infra_error=None,
    )


def test_fixing_age_does_not_clear_a_tool_or_memory_failure() -> None:
    assert blockers(failed_with_age()) == {"ages"}
    for failure in (
        dict(tool_ok=False),
        dict(false_claim=True),
        dict(memory_ok=False),
        dict(abandoned=True),
    ):
        trial = failed_with_age()
        flags = trial["flags"]
        assert isinstance(flags, dict)
        flags.update(failure)
        assert blockers(trial) == {"ages", "other"}


@pytest.mark.parametrize(
    "changes",
    [
        dict(step_unavailable="choice"),
        dict(infra_error="timeout"),
        dict(memory_layers={"L3": False}),
        dict(turns=[]),
    ],
)
def test_incomplete_or_unsafe_trials_cannot_be_directly_repaired(
    changes: dict[str, object],
) -> None:
    assert blockers(failed_with_age() | changes) == {"ages", "other"}
