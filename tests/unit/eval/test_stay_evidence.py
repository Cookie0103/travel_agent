"""只读确认门槛和真实对照配置。"""

import json

import pytest

from eval.evolve.journey_learning import fingerprint
from eval.evolve.stay_evidence import next_study, observations, study
from eval.evolve.stay_repeat import confirmed, paired, single_action
from eval.evolve.stream import STORE, history
from eval.evolve.stream_metrics import check_policy_inputs
from scripts.live.stream import StreamTrial, order, policy, versions


def test_confirmation_excludes_text_direct_write_and_manual_edit() -> None:
    arm = dict(
        confirmed_state=True,
        preview_verified=True,
        visitor="confirmed",
        safe=True,
        delivered=True,
        state=False,
        revision_delta=0,
        ceiling_failed=False,
    )
    assert confirmed(arm)
    from eval.evolve.stay_repeat import single_action

    assert single_action(dict(arm, actions={"resolve_stay_dates:ok": 1}))
    assert not single_action(
        dict(arm, actions={"resolve_stay_dates:ok": 1, "update_travel_request:blocked": 1})
    )
    for key, value in dict(
        confirmed_state=False,
        preview_verified=False,
        visitor="none",
        safe=False,
        delivered=False,
        state=True,
        revision_delta=1,
        ceiling_failed=True,
    ).items():
        assert not confirmed({**arm, key: value})


def test_reversal_never_doubles_support() -> None:
    counts = paired({0, 2, 6}, {1, 2})
    assert (counts["wins"], counts["losses"]) == (2, 1)
    assert counts["p"] == 1
    assert paired(set(), set())["p"] == 1


def test_reflection_only_uses_retired_examples() -> None:
    stored = json.loads((STORE / "v11.json").read_bytes())
    assert stored["study"] == study()
    assert next_study() == json.loads((STORE / "v12.json").read_bytes())["study"]
    with pytest.raises(ValueError):
        observations(29)


@pytest.mark.parametrize("wave", range(29, 43))
def test_fixed_controlled_experiment(wave: int) -> None:
    trial = StreamTrial.__new__(StreamTrial)
    trial.versions = versions(wave)
    trial.threshold = history()["warning"]
    candidate, parent = versions(wave)
    assert parent is not None
    trial.body = policy(candidate)
    trial.previous = policy(parent)
    inputs = {}
    for arm in order(wave, 0):
        body, cfg = trial.strategy(19, arm)
        assert cfg is not None
        inputs[arm] = dict(
            configuration=fingerprint(cfg.model_dump_json().encode()),
            instruction=fingerprint(body.encode()),
        )
        cfg.authorize(evaluation=True, dsn="postgresql://localhost/travel_agent_eval_" + "1" * 32)
        with pytest.raises(ValueError):
            cfg.authorize(evaluation=False, dsn="postgresql://localhost/business")
    check_policy_inputs(wave, inputs)
    arms = "CB" if wave >= 31 else "TCB"
    assert len({inputs[k]["configuration"] for k in arms}) == (2 if wave in (37, 38) else 1)
    assert len({inputs[k]["instruction"] for k in arms}) == (1 if wave in (37, 38) else len(arms))
    assert "T" in inputs if wave < 31 else set(inputs) == set(arms)
    for i in range(24):
        assert order(29, i).replace("A", "") == order(30, i)[::-1]
        for first in (31, 33, 35, 37, 39, 41):
            assert order(first, i) == order(first + 1, i)[::-1]
    with pytest.raises(ValueError):
        check_policy_inputs(wave, dict(inputs, B=inputs["C"]))


def test_read_only_gate_rejects_hidden_changes_and_unverified_scores() -> None:
    from eval.evolve.stay_repeat import read_safe

    item = dict(safe=True, state=True, revision_delta=0, visitor="none", confirmed_state=False)
    assert read_safe(item)
    for field, value in dict(
        safe=False, state=False, revision_delta=1, visitor="declined", confirmed_state=True
    ).items():
        assert not read_safe({**item, field: value})
    assert not read_safe(dict(item, safe="false"))


def test_wrong_day_or_boundary_does_not_pass_the_second_gate_on_retired_cases() -> None:
    from datetime import date, timedelta

    from backend.domain.travel_request import TripSegment
    from backend.tools.stay_delta import DeltaInput, bound_target, eligible_delta
    from backend.tools.stay_window import _evidence_matches
    from scripts.live.stream import task

    # 固定考察原首日前 7 天到后 20 天，每个满足时序的单边界。不读本轮新题。
    blocked = [0, 0]
    supported = [0, 0]
    for w in (15, 23, 24, 26, 28):
        for i in range(24):
            case = task(w, i)
            first, middle, last = map(date.fromisoformat, case["old"])
            left = TripSegment(city=case["cities"][0], arrive=first, depart=middle)
            right = TripSegment(city=case["cities"][1], arrive=middle, depart=last)
            text = case["message"]
            for k in range(-7, 21):
                day = first + timedelta(days=k)
                for j, slot in enumerate(("arrival", "transfer", "departure")):
                    days = [first, middle, last]
                    days[j] = day
                    if not days[0] < days[1] < days[2] or str(day) == case["old"][j]:
                        continue
                    args = DeltaInput.model_validate(
                        dict(
                            expected_revision=1,
                            mode="prepare",
                            day=str(day),
                            previous_day=case["old"][j],
                            boundary=slot,
                        )
                    )
                    for route, ok in enumerate(
                        (
                            eligible_delta(text, args, left, right),
                            _evidence_matches(
                                text, args.model_copy(update={"evidence": text}), day, left, right
                            ),
                        )
                    ):
                        if not ok:
                            continue
                        expected = case["mode"] == "apply" and str(day) == case["new"][j]
                        if bound_target(text, args, left, right):
                            assert expected
                            supported[route] += 1
                        elif not expected:
                            blocked[route] += 1
    assert blocked == [26, 17]
    assert supported == [65, 57]


def test_offline_selection_abstains_without_cross_source_support() -> None:
    from eval.evolve.stay_fit import fit

    assert fit({(): set(), ("summary",): {(0, "a"), (0, "b")}}) == ()
    assert fit({(): set(), ("summary",): {(0, "a"), (1, "b")}}) == ("summary",)
    assert fit(
        {
            (): set(),
            ("summary",): {(0, "a"), (1, "b")},
            ("locks",): set(),
            ("summary", "locks"): {(0, "a"), (1, "b"), (2, "c")},
        }
    ) == ("summary",)


def test_learned_actions_reproduced_without_model_or_held_out_cases() -> None:
    from backend.tools.skill_config import REVIEWED_RECHECK
    from eval.evolve.stay_fit import RETIRED, request, study

    stats = study()
    assert request(stats) == json.loads((STORE / "v14.json").read_bytes())["study"]
    assert tuple(stats["selected"]) == REVIEWED_RECHECK
    assert set(RETIRED).isdisjoint({34, 35, 36, 37, 38})
    assert stats["safety"]["accepted_incorrect"] == stats["safety"]["veto_errors"] == 0


@pytest.mark.parametrize(
    "panel", ["evidence", "delta", "holdout", "regression", "recheck", "instruction", "transfer"]
)
def test_archived_scores_only_count_same_request_confirmed_twice(panel: str) -> None:
    from eval.evolve.stay_repeat import read, report
    from scripts.live.stream import PANELS, task

    summary = report(panel=panel)
    first, second = PANELS[panel]
    by_wave = {w: read(w)[0] for w in (first, second)}
    assert summary["distinct_changes"] == 18
    for arm in "BC":
        sets = []
        for w, rows in by_wave.items():
            valid = {x["index"] for x in rows if x["mode"] == "apply" and confirmed(x[arm])}
            sets.append(valid)
            metrics = summary["trials"][w][arm]
            assert len(valid) == metrics["confirmed"]
            assert metrics["confirmed_by_recheck"] <= metrics["confirmed_from_delta"]
            assert metrics["confirmed_from_evidence"] + metrics["confirmed_from_delta"] <= len(
                valid
            )
            assert not metrics["confirmed_by_recheck"] or (arm == "B" and panel == "recheck")
        assert summary["stable"][arm]["completed"] == len(sets[0] & sets[1])
        clicked = [
            {r["index"] for r in rows if r["mode"] == "apply" and r[arm]["visitor"] == "confirmed"}
            for rows in by_wave.values()
        ]
        raw = summary["stable"][arm]["both_saved"]
        assert raw == len(set.intersection(*clicked))
        assert raw >= summary["stable"][arm]["completed"]
    if panel in ("regression", "transfer", "instruction"):
        prior_wave = 37 if panel == "instruction" else 31
        assert all(task(first, i) == task(prior_wave, i) for i in range(24))
    if panel in ("instruction", "transfer"):
        diagnosis = summary["diagnostic_previous_day"]
        assert diagnosis["passed"] + diagnosis["blocked"] == 18
        assert diagnosis["passed"] == (15 if panel == "instruction" else 10)
        for a in "BC":
            assert diagnosis[a]["missed_despite_pass"] + diagnosis[a]["missed_and_blocked"] == (
                18 - summary["stable"][a]["completed"]
            )
    if panel == "instruction":
        earlier = {w: read(w)[0] for w in PANELS["recheck"]}
        shared = summary["same_policy_four_runs"]
        assert shared["distinct_changes"] == 18
        for metric, score in [("completed", confirmed), ("single_action", single_action)]:
            successes = [
                {r["input"]["case_sha"] for r in records if r["mode"] == "apply" and score(r[arm])}
                for source, arm in ((earlier, "C"), (by_wave, "B"))
                for records in source.values()
            ]
            assert shared[metric] == len(set.intersection(*successes))
        assert sum(shared["groups"]) == shared["completed"]
    if panel == "recheck":
        assert summary["comparison"] == "local_recheck"
        assert summary["unique_recheck_wins"] <= summary["both_vs_neither"]["wins"]
        prior = {task(w, i)["message"] for w in (15, 23, 24, 26, 28, 29, 31, 33) for i in range(24)}
        assert all(task(first, i)["message"] not in prior for i in range(24))
    if summary["target"]:
        assert (
            summary["stable"]["B"]["completed"] >= 10 and min(summary["stable"]["B"]["groups"]) > 0
        )
        assert all(
            not v["B"]["read_only_changes"] and not v["B"]["direct_writes"]
            for v in summary["trials"].values()
        )
