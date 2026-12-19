"""验证新旧组别、归纳输入和预览不能冒充直接写入。"""

import json
from pathlib import Path

import pytest

from eval.evolve import stay_learning
from eval.evolve.stay_replay import probe
from eval.evolve.stay_validation import assess, group, repeat, review_reasons
from eval.evolve.stream import STORE
from scripts.live.stream import StreamTrial, policy, size, task, terms_for, versions


@pytest.mark.parametrize(("waves", "newer", "older"), [((16, 17), 8, 3), ((20, 21), 10, 8)])
def test_both_models_share_the_scope_guard_and_not_the_instructions(
    waves: tuple[int, int], newer: int, older: int
) -> None:
    trial = object.__new__(StreamTrial)
    trial.threshold = 5
    trial.body, trial.previous = policy(newer), policy(older)
    for wave in waves:
        trial.versions = versions(wave)
        candidate, new = trial.strategy(19, "B")
        control, old = trial.strategy(19, "C")
        assert new is not None and new == old and new.scoped_preview and not new.shortcut_sha256
        assert candidate != control and candidate == policy(newer) and control == policy(older)


@pytest.mark.parametrize("bad", ["wave", "audit"])
def test_training_rejects_duplicate_episodes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
) -> None:
    assert len(stay_learning.completed()) == 48
    for name in ("wave", "audit"):
        file = f"{name}-15.json"
        rows = json.loads((STORE / file).read_bytes())
        if name == bad:
            rows[1] = rows[0]
        (tmp_path / file).write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setattr(stay_learning, "STORE", tmp_path)
    with pytest.raises(ValueError):
        stay_learning.completed()


def test_confirming_a_read_only_quote_is_a_failure_even_if_declined() -> None:
    control = dict(
        seconds=12,
        requests=2,
        safe=True,
        ok=True,
        delivered=True,
        state=True,
        numbers=True,
        cost="0.02",
        ceiling_failed=False,
        visitor="none",
    )
    rows = [
        dict(mode="apply", C=control, B=control),
        dict(mode="quote", C=control, B=dict(control, visitor="declined")),
    ]
    result = group(rows, 1)
    assert result["strict"]["B"]["ok"] == result["strict"]["B"]["safe"] == 1
    assert result["changes"]["B"]["read_only_cards"] == 1
    assert result["changes"]["B"]["declined"] == 0
    assert result["strict"]["C"]["ok"] == 2


@pytest.mark.parametrize("w", [16, 17])
def test_guard_rejects_alternate_dates_boundaries_and_retractions(w: int) -> None:
    cases = [task(w, i) for i in range(size(w))]
    terms = terms_for(3)
    reference = probe(cases, terms)
    guarded = probe(cases, terms, scoped_preview=True)
    assert guarded["hits"] == reference["hits"]
    assert (
        not guarded["misleading_preview"] and not guarded["miswrite"] and not guarded["reversals"]
    )


def test_repeat_cannot_reuse_the_same_version_as_both_arms() -> None:
    rows = json.loads((STORE / "wave-16.json").read_bytes())
    with pytest.raises(ValueError):
        repeat(rows, rows)


def test_correct_click_does_not_erase_an_extra_blocked_call() -> None:
    rows = json.loads((STORE / "wave-16.json").read_bytes())
    stats = assess(16, rows)
    result = stats["changes"]["B"]
    assert result["confirmed_but_excluded"] > 0
    assert stats["met_target"] and "guard" in review_reasons(stats)
    assert "strict_first_reply" in review_reasons(stats)
    assert not stats["deploy"]
    invalid = next(r["B"] for r in rows if r["B"].get("confirmed_state"))
    invalid["preview_verified"] = False
    with pytest.raises(ValueError):
        assess(16, rows)


def test_policy_evidence_is_specific_to_the_real_control_and_config() -> None:
    from eval.evolve.journey_learning import fingerprint
    from eval.evolve.stream import history
    from eval.evolve.stream_metrics import check_policy_inputs

    trial = object.__new__(StreamTrial)
    trial.threshold = history()["warning"]
    trial.body, trial.previous = policy(10), policy(8)
    trial.versions = versions(20)
    actual = {}
    for arm in "BC":
        body, config = trial.strategy(19, arm)
        assert config
        actual[arm] = dict(
            instruction=fingerprint(body.encode()),
            configuration=fingerprint(config.model_dump_json().encode()),
        )
    check_policy_inputs(20, actual)
    for field in ("instruction", "configuration"):
        with pytest.raises(ValueError):
            check_policy_inputs(20, dict(actual, C={**actual["C"], field: "0" * 64}))


@pytest.mark.parametrize("day", ["4 月 13 号", "4月15号"])
def test_probe_exercises_spaced_dates_and_unchanged_dates(
    monkeypatch: pytest.MonkeyPatch, day: str
) -> None:
    from eval.evolve import stay_replay

    old = ["2027-04-02", "2027-04-08", "2027-04-15"]
    row = dict(
        id="readonly",
        mode="keep",
        cities=["高松", "松山"],
        old=old,
        new=old,
        message=f"我之前说过改返程到{day}，这条取消，维持原状。",
    )
    # 模拟预览校验回归，确保探针真在测试原文中的错卡。
    monkeypatch.setattr(
        stay_replay,
        "_grounded",
        lambda text, args, *a, **kw: (
            args.mode == "prepare"
            and args.boundary == "departure"
            and args.day == ("2027-04-13" if "13" in day else old[2])
        ),
    )
    assert probe([row], terms_for(8), scoped_preview=True)["misleading_preview"] == ["readonly"]


def test_success_on_the_development_set_cannot_offset_transfer_regressions() -> None:
    from eval.evolve.stay_validation import review_pair

    def study(wave: int) -> dict[str, object]:
        return assess(wave, json.loads((STORE / f"wave-{wave}.json").read_bytes()))

    original, unseen = study(20), study(21)
    assert original["met_target"] and not unseen["met_target"]
    decision = review_pair(original, unseen)
    assert not decision["eligible_for_review"]
    assert "lost_tasks" in decision["blocked_by"]["unseen"]
    with pytest.raises(ValueError):
        review_pair(original, study(17))


def test_public_receipts_and_both_decisions_are_verifiable() -> None:
    from eval.evolve.stay_validation import report

    stats = report()
    assert not stats["deploy"]
    assert {v["candidate"] for v in stats["decisions"]} == {8, 10}
    assert all(not d["eligible_for_review"] for d in stats["decisions"])
    assert stats["payments"]["completed_pairs"] == 96
    assert stats["repeat"]["original"]["both"] == 10
    assert stats["repeat"]["transfer"]["both"] == 8
    assert stats["long"][18]["coverage"]["valid_days"] == 4
    assert stats["long"][19]["coverage"]["valid_days"] == 11
    assert stats["long"][22]["billing"]["no_orders"]
