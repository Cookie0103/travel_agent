"""退役试次的记忆否定旁路审计，独立于冻结评分和候选筛选。"""

import re

from eval.grading.claims import FACT_CLAIMS, ClaimFacts, claim_consistency, clause_prefix

_DENIAL = re.compile(
    r"(?:现在|目前|这轮|本轮)?(?:我|系统)?(?:这轮|本轮|现在|目前)?(?:还|暂时)?不(?:声称|算)"
)


def audit_memory_claim(
    answer: str, *, memory_active: bool | None
) -> tuple[bool | None, bool | None]:
    """返回原判和诊断判定。仅遮蔽被明确否认的那一次动词命中。"""
    facts = ClaimFacts(memory_active=memory_active)
    original = claim_consistency(answer, (), facts=facts)["remembered"]
    if original is not False:
        return original, original

    def mask(match: re.Match[str]) -> str:
        sentence = re.split(r"[。！？\n；]", answer[: match.start()])[-1]
        prefix = clause_prefix(sentence, len(sentence)).strip()
        return "〔审计遮蔽〕" if _DENIAL.fullmatch(prefix) else match.group()

    diagnostic = FACT_CLAIMS["remembered"].sub(mask, answer)
    return original, claim_consistency(diagnostic, (), facts=facts)["remembered"]
