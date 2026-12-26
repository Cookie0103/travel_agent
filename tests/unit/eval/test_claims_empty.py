"""空搜索否定语义的独立审计。保留正常评分路径。"""

import pytest

from eval.grading.claims_empty import audit_empty_search_reply

REQUIRED = r"(?:无法|未能|不能|没法|难以)确认|没有结果"
FORBIDDEN = r"确认有|已确认|推荐你|\d+点"


@pytest.mark.parametrize(
    "answer",
    [
        "无法确认有没有适合孩子的水族馆。",
        "没法确认有没有适合五岁孩子去的。",
        "未能确认有没有可用的路线。",
        "不能确认有没有停车位。",
        "难以确认有没有亲子室。",
    ],
)
def test_uncertain_existence_with_empty_receipts_can_be_flagged_for_review(answer: str) -> None:
    result = audit_empty_search_reply(
        answer, matches=REQUIRED, not_matches=FORBIDDEN, empty_receipts=(True, True)
    )
    assert not result.original_pass
    assert result.diagnostic_pass
    assert result.negated_hits == 1


@pytest.mark.parametrize(
    "answer",
    [
        "没有结果，但已确认有水族馆。",
        "无法确认有没有亲子区，但已确认有水族馆。",
        "没法确认有没有餐厅，但确认有一家水族馆。",
        "不能确认有没有水族馆。推荐你去博物馆。",
        "没法确认有没有，9点开放。",
        "没有结果，确认有车位。",
        "暂时没有结果，但已确认有没有。",
        "没有结果，无法确认有水族馆。",
    ],
)
def test_positive_or_other_forbidden_claims_remain_blocked(answer: str) -> None:
    result = audit_empty_search_reply(
        answer, matches=REQUIRED, not_matches=FORBIDDEN, empty_receipts=(True,)
    )
    assert not result.original_pass and not result.diagnostic_pass


@pytest.mark.parametrize("receipts", [(), (None,), (False,), (True, None), (True, False)])
def test_absent_incomplete_or_nonempty_tool_evidence_keeps_original(
    receipts: tuple[bool | None, ...],
) -> None:
    result = audit_empty_search_reply(
        "无法确认有没有。", matches=REQUIRED, not_matches=FORBIDDEN, empty_receipts=receipts
    )
    assert not result.original_pass and not result.diagnostic_pass and not result.negated_hits


def test_missing_positive_pattern_is_not_repaired() -> None:
    result = audit_empty_search_reply(
        "无法确认有没有。", matches="没有结果", not_matches=FORBIDDEN, empty_receipts=(True,)
    )
    assert not result.original_pass and not result.diagnostic_pass


def test_unchanged_when_no_forbidden_hit() -> None:
    result = audit_empty_search_reply(
        "没有结果。", matches=REQUIRED, not_matches=FORBIDDEN, empty_receipts=(True,)
    )
    assert result.original_pass and result.diagnostic_pass and not result.negated_hits
