"""三组按旅程配对，按用户原话补入同行情境，抽样不得引用答案或旧任务分数。"""

import hashlib
import re

from eval.v3.business_suite import COUNTS, LOCK_SHA, locked
from eval.v3.cases import V3Case
from eval.v3.historical import EXPOSED, group
from eval.v3.historical import draw as previous

LEGACY = "373df692fafca56271024961d5164862b2a3874f"
SEED = f"travel-three-v1:{LOCK_SHA}:{LEGACY}"
ARMS = ("legacy", "off", "on")
SIGNAL = re.compile(r"(?:没(?:有)?|无|不带|没带)(?:小孩|孩子|儿童|娃|宝宝|小朋友)|\d{1,2}岁")


def has_signal(c: V3Case) -> bool:
    return any(SIGNAL.search("".join((s.say or "").split())) for s in c.user_script)


def draw() -> list[V3Case]:
    def rank(c: V3Case) -> bytes:
        return hashlib.sha256(f"{SEED}:{c.case_id}".encode()).digest()

    pool = sorted(locked(False), key=rank)
    excluded = {c.case_id for c in previous() + locked(False, sample=True)} | EXPOSED
    seen = {c.seed_id for c in pool if c.case_id in excluded}
    if not all(c.seed_id for c in pool):
        raise ValueError("来源旅程不全")
    chosen = []
    for category in COUNTS:
        first = next(c for c in pool if group(c) == category and c.seed_id not in seen)
        chosen.append(first)
        seen.add(first.seed_id)
    for c in sorted(pool, key=lambda c: not has_signal(c)):
        if c.seed_id not in seen:
            chosen.append(c)
            seen.add(c.seed_id)
        if len(chosen) == 18:
            return chosen
    raise ValueError("独立旅程不足")


def schedule(cases: list[V3Case]) -> list[tuple[str, str, int]]:
    result: list[tuple[str, str, int]] = []
    for index, case in enumerate(cases):
        arms = ARMS if index % 2 == 0 else ARMS[::-1]
        for k in range(3):
            result.extend((a, case.case_id, k + 1) for a in arms[k:] + arms[:k])
    return result
