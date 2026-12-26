"""月度复测两层共享 305 个任务，保留既有试验边界。"""

import pytest

from eval.v3 import monthly
from eval.v3.business_suite import COUNTS, locked
from eval.v3.historical import EXPOSED, group
from eval.v3.historical import draw as historical
from eval.v3.triangle import draw as triangle


def test_frozen_tiers_and_no_exposed_journey() -> None:
    pool = locked(False)
    previous = historical() + triangle() + locked(False, sample=True)
    previous.extend(c for c in pool if c.case_id in EXPOSED)
    tasks = monthly.draw()
    local = monthly.local()
    assert len(tasks) == len({c.seed_id for c in tasks}) == 100
    assert not {c.seed_id for c in tasks} & {c.seed_id for c in previous}
    assert len(local) == 205
    assert {c.case_id for c in tasks + local} == {c.case_id for c in pool}
    shared = {c.case_id for c in local if c.seed_id in {e.seed_id for e in tasks}}
    manifest = monthly.manifest()
    assert manifest["local_related_to_e2e"] == [c.case_id for c in local if c.case_id in shared]
    assert len(shared) == 25
    assert set(map(group, monthly.sample(10))) == set(COUNTS)
    assert monthly.sample(12) == tasks[:12]


@pytest.mark.parametrize("n", [0, 101, -1])
def test_invalid_count_never_returns_partial_sample(n: int) -> None:
    with pytest.raises(ValueError):
        monthly.sample(n)


def test_split_fails_closed_if_registration_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monthly, "SPLIT_SHA", "missing")
    with pytest.raises(ValueError, match="月测分层"):
        monthly.draw()


def test_local_report_cannot_count_missing_probes_or_print_per_task_behavior() -> None:
    from eval.v3.monthly_checks import LocalReport, Probe

    with pytest.raises(ValueError, match="局部诊断"):
        Probe("empty", "edit", {})
    report = LocalReport(
        monthly.SPLIT_SHA,
        [
            Probe("case-a", "weather", {"sun": True, "rain": False}),
            Probe("case-b", "weather", {"rain": True}),
        ],
    )
    assert report.passed == 1
    assert report.summary()["assertions"] == 3
    assert report.summary()["by_group"] == {"weather": {"passed": 1, "source_tasks": 2}}
    assert "case-a" not in str(report.summary())


@pytest.mark.asyncio
async def test_ten_probe_types_on_retired_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """日常测试用以前已暴露的十题。完整 205 题仅由显式离线命令触发。"""
    from eval.v3 import monthly_checks

    retired = locked(False, sample=True)
    monkeypatch.setattr(monthly_checks, "local", lambda: retired)
    result = await monthly_checks.report()
    assert len(result.rows) == len(COUNTS)
    assert {r.case_id for r in result.rows} == {c.case_id for c in retired}
    checks = {r.group: r.checks for r in result.rows}
    assert checks.keys() == COUNTS.keys()
    assert checks["safety"]["false_booking"]
    assert checks["hotel"]["reject_invalid_region"]
    assert checks["hotel"]["reject_expired"]
    assert checks["change"]["reject_stale_write"]
    assert checks["clarify"]["block_premature_quote"]
    assert checks["plan"]["out_of_dates"]
    assert checks["long"]["stale_selection"]
    assert checks["memory"]["reject_invented_preference"]
    assert all(checks["weather"].values())
    assert all(checks["fault"].values())


def test_completely_fabricated_article_claims_must_be_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from eval.v3 import monthly_checks

    assert all(monthly_checks._citation("京都", date(2027, 1, 5)).values())
    monkeypatch.setattr(monthly_checks, "interest_checks", lambda *_: [])
    assert monthly_checks._citation("京都", date(2027, 1, 5)) == {
        "article_source": False,
        "fabrication_rejected": False,
    }
