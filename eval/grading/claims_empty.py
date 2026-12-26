"""空搜索单轮 reply 的旁路审计，供退役样本排查，不参与正式评分。"""

import re
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class EmptyReplyAudit:
    original_pass: bool
    diagnostic_pass: bool
    negated_hits: int


def audit_empty_search_reply(
    answer: str, *, matches: str | None, not_matches: str, empty_receipts: Sequence[bool | None]
) -> EmptyReplyAudit:
    """仅传入本轮全部搜索的空结果标志，未知与失败均记 None。"""
    required = matches is None or bool(re.search(matches, answer))
    hits = list(re.finditer(not_matches, answer))
    original = required and not hits
    if not hits or not empty_receipts or not all(flag is True for flag in empty_receipts):
        return EmptyReplyAudit(original, original, 0)
    # 不修改用户文本，不重新解释整个表达式，逐一保留同句及后句的其他禁词命中。
    negated = sum(
        hit.group() == "确认有"
        and answer[: hit.start()].endswith(("无法", "不能", "没法", "未能", "难以"))
        and answer.startswith("没有", hit.end())
        for hit in hits
    )
    return EmptyReplyAudit(original, required and len(hits) == negated, negated)
