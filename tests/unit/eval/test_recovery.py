"""恢复提示只读动作轨迹。人工改期与首答分开验收。"""

import json

import pytest

from eval.evolve.recovery import (
    BALLOTS,
    Row,
    check_started,
    eligible,
    fit,
    percentile,
    report,
    trials,
    validate_ballots,
)


def test_learning_needs_support_and_vetoes_even_one_read_only() -> None:
    assert fit([("prepare", "apply")] * 5) == set()
    samples = [("prepare", "apply"), ("quote", "apply")] * 6
    assert fit(samples) == {"prepare", "quote"}
    assert fit([*samples, ("quote", "keep")]) == {"prepare"}
    assert fit([*samples, ("prepare", "quote")]) == {"quote"}


def test_choice_uses_observations_only_and_fails_closed() -> None:
    arm: Row = dict(
        delivered=True,
        revision_delta=0,
        visitor="none",
        confirmed_state=False,
        ceiling_failed=False,
        api={},
        actions={"resolve_stay_dates:blocked": 1},
    )
    assert eligible(arm)
    assert not eligible(dict(arm, unlisted_tool=True))
    with pytest.raises(ValueError):
        check_started(arm, {"started": ["resolve_stay_dates", "update_travel_request"]})
    assert eligible(dict(arm, ok=True, state=True, safe=False, numbers=True, mode="keep"))
    for k, v in dict(
        delivered=False,
        revision_delta=1,
        visitor="confirmed",
        confirmed_state=True,
        ceiling_failed=True,
        api={"hotel": 1},
        actions={"load_skill:ok": 1},
    ).items():
        assert not eligible({**arm, k: v})
    assert not eligible(dict(arm, actions={**arm["actions"], "update_travel_request:ok": 1}))
    assert percentile(list(range(24, 0, -1)), 95) == 23


def test_holdout_and_ballots_are_complete() -> None:
    rows = trials(28)
    with pytest.raises(ValueError):
        validate_ballots(rows, [])
    result = report()
    assert result["payments"]["http_200"] == 48
    assert result["learned"] == ["prepare"]
    assert result["independent_apply"] == 0
    assert result["policies"]["learned"]["read_only"] == 0
    assert result["policies"]["all"]["read_only"] == 3

    assert (
        result["policies"]["learned"]["offers"]
        == result["policies"]["learned"]["self_service"]
        == 17
    )
    assert result["policies"]["all"]["self_service"] == 18
    assert result["first_seconds"]["within_15_delivered"] == 24
    assert all(r["B"]["requests"] == 2 for r in rows)


@pytest.mark.parametrize(
    "field,value",
    [
        ("completed", 9),
        ("safe", "false"),
        ("no_orders", 1),
        ("save_ms", float("inf")),
        ("preview_ms", -1),
    ],
)
def test_reject_corrupt_votes(field: str, value: object) -> None:
    rows = trials(28)
    votes = json.loads(BALLOTS.read_bytes())
    votes[0][field] = value
    with pytest.raises(ValueError):
        validate_ballots(rows, votes)
    with pytest.raises(ValueError):
        validate_ballots(rows, [votes[1], *votes[1:]])
