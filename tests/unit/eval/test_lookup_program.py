"""检索候选仅压缩可以证明无效的本地重试，保留新证据与边界条件。"""

from dataclasses import replace

import pytest

from backend.domain.catalog import PlaceSearchInput
from backend.domain.external_data import ExternalAttempt
from backend.tools.contracts import ToolResult
from backend.tools.lookup_program import LookupProgram, before_retry
from eval.evolve.lookup_program import experiment, targets

PREVIOUS = PlaceSearchInput(city="京都", query="不存在的庭园")
QUOTA = ExternalAttempt(kind="quota_exhausted", cap_scope="daily", limit=10, used=10)
GAP = ToolResult(
    {"places": []},
    empty=True,
    data_mode="snapshot",
    external=QUOTA,
    model_data={"places": [], "recovery": {"op": "report_gap"}},
)
WIDER = replace(
    GAP,
    model_data={"places": [], "recovery": {"op": "omit_query", "requires_user_approval": True}},
)
RULE = LookupProgram("probe", "repeat")


def check(
    result: ToolResult = GAP,
    *,
    current: PlaceSearchInput = PREVIOUS,
    blocked: bool = True,
    possible_hit: bool = False,
) -> ToolResult | None:
    return before_retry(
        RULE,
        PREVIOUS,
        result,
        current,
        places_blocked=blocked,
        snapshot_hit=lambda _: possible_hit,
    )


def test_preserve_distinct_names_with_available_alternatives_and_keep_approval() -> None:
    other = PlaceSearchInput(city="京都市", query="另一处地点")
    assert check(WIDER, current=other) is None
    assert check(GAP, current=other) is not None
    same = check(WIDER)
    assert same and same.code == "blocked" and "quota_empty_skipped" in same.detail
    assert not same.evidence_ids and not same.external and not same.data
    assert "授权" in same.suggestion
    assert WIDER.code is None and WIDER.model_data and WIDER.model_data["recovery"]


@pytest.mark.parametrize(
    "result",
    [
        replace(GAP, data_mode="live"),
        replace(GAP, empty=False),
        replace(GAP, evidence_ids=("new",)),
        replace(GAP, data={"places": [{"name": "真实命中"}]}),
        replace(GAP, code="validation"),
        replace(GAP, model_data=None),
        replace(GAP, model_data={"places": [{"name": "新结果"}], "recovery": {"op": "report_gap"}}),
        replace(GAP, external=None),
        replace(GAP, external=ExternalAttempt(kind="timeout")),
        replace(GAP, external=ExternalAttempt(kind="not_found_empty")),
        replace(GAP, external=ExternalAttempt(kind="quota_exhausted", cap_scope="run")),
        replace(GAP, external=QUOTA.model_copy(update={"attempts": 1})),
        replace(GAP, model_data={"recovery": {"op": "omit_query"}}),
    ],
)
def test_non_quota_or_unproven_history_does_not_skip(result: ToolResult) -> None:
    assert check(result) is None


def test_expired_quotas_new_cache_and_changed_filters_still_reach_tool() -> None:
    assert check(blocked=False) is None
    assert (
        before_retry(RULE, PREVIOUS, GAP, PREVIOUS, places_blocked=True, snapshot_hit=None) is None
    )
    assert check(possible_hit=True) is None
    for fields in ({"city": "奈良"}, {"category": "garden"}, {"indoor": True}, {"query": ""}):
        assert check(current=PREVIOUS.model_copy(update=fields)) is None


def test_disjoint_goals_and_safe_savings_on_counterfactuals() -> None:
    assert targets("reflection").isdisjoint(targets("validation"))
    report = experiment()
    assert report.approved_for_review
    assert report.rejected > 0
    assert report.attempts == 199
    assert report.fixed_executed == 5
    assert 0 < report.candidate_executed < report.fixed_executed
    for scores in (report.reflection, report.validation):
        assert scores.regressions == 0
        assert scores.avoided > 0
        assert scores.protected > 0
