"""诊断中的落库、假设和真实交付必须分开。"""

import pytest

from scripts.devtools.rsi_delivery_gaps import report, summarize
from scripts.devtools.rsi_outcomes import comparison_report


def test_storage_is_not_a_delivered_acknowledgement() -> None:
    data = report(verify_local=False)
    primary = data["batches"]["338"]
    assert primary["legacy"]["delivered"] == dict(passed=19, covered=7, stable=6)
    assert primary["on"]["delivered"] == dict(passed=22, covered=10, stable=5)
    assert primary["on"]["business"] == dict(passed=26, covered=10, stable=7)
    assert len(primary["stored_without_reply"]) == 4
    assert primary["on"]["minimum_extra_passes"] == 4
    assert data["new_model_rates"] is None and data["new_model_trials"] == 0
    assert data["decision"] == "offline_only"
    assert data["needed_for_30"] == [65, 25, 20]


def test_missing_or_repeated_trials_do_not_enter_the_diagnostic() -> None:
    rows = [r for r in comparison_report()["trials"] if r["arm"] == "on" or r["arm"] == "legacy"]
    for wrong in (rows[1:], rows + [rows[0]], [dict(rows[0], delivered=1), *rows[1:]]):
        with pytest.raises(ValueError):
            summarize(wrong)
