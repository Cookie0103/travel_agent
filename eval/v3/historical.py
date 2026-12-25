"""固定独立旅程的前后对照。两版共享同一批脚本、工具供给和终态判分。"""

import hashlib
from collections import Counter

from eval.v3.business_suite import COUNTS, LOCK_SHA, locked
from eval.v3.cases import V3Case

BEFORE = "4a432d091c9749b69bf3595a4f71c99342f896a2"
AFTER = "e0bee5e50de448dafcfd48a8689e7c8307f37508"
BRIDGE = "e9c271c692e990cf77b70db045bba45494129169"
ARMS = ("pre-rsi", "current")
REVISIONS = dict(zip(ARMS, (BEFORE, AFTER), strict=True))
# P-328 以外补抽登记的四题（含未跑完），以及单测中出现的题目。
EXPOSED = frozenset(
    {
        "biz-change-020",
        "biz-weather-022",
        "biz-fault-008",
        "biz-long-007",
        "biz-hotel-001",
        "biz-weather-001",
    }
)
SEED = f"historical-system-v1:{LOCK_SHA}:{BEFORE}:{AFTER}"


def _rank(key: str) -> bytes:
    return hashlib.sha256(f"{SEED}:{key}".encode()).digest()


def group(case: V3Case) -> str:
    return case.case_id.split("-")[1]


def draw() -> list[V3Case]:
    all_cases = locked(False)
    excluded = {c.case_id for c in locked(False, sample=True)} | EXPOSED
    seen = {c.seed_id for c in all_cases if c.case_id in excluded}
    if not all(c.seed_id for c in all_cases) or Counter(map(group, all_cases)) != COUNTS:
        raise ValueError("来源或分层不全")
    # 按 305 题的类别占比，最大余数法分配。每个旅程家族只抽一道。
    quotas = {k: n * 36 // len(all_cases) for k, n in COUNTS.items()}
    ranked = sorted(COUNTS, key=lambda k: -(COUNTS[k] * 36 % len(all_cases)))
    for k in ranked[: 36 - sum(quotas.values())]:
        quotas[k] += 1
    selected = []
    for case in sorted(all_cases, key=lambda c: _rank("draw:" + c.case_id)):
        k = group(case)
        if quotas[k] and case.seed_id not in seen:
            selected.append(case)
            seen.add(case.seed_id)
            quotas[k] -= 1
    if len(selected) != 36:
        raise ValueError("可用旅程不足")
    return sorted(selected, key=lambda c: _rank("order:" + c.case_id))


def schedule(cases: list[V3Case]) -> list[tuple[str, str, int]]:
    return [
        (arm, case.case_id, trial)
        for index, case in enumerate(cases)
        for trial in (1, 2, 3)
        for arm in (ARMS if (index + trial) % 2 else ARMS[::-1])
    ]
