"""按来源旅程冻结月测分层。抽样只读取身份与类别，不访问预期结果或旧成绩。"""

import hashlib
import json
from collections import Counter

from eval.v3.business_suite import COUNTS, LOCK_SHA, locked
from eval.v3.cases import V3Case
from eval.v3.historical import EXPOSED, group
from eval.v3.historical import draw as history
from eval.v3.triangle import draw as triangle

SEED = f"monthly-v1:{LOCK_SHA}"
SIZE = 100
SPLIT_SHA = "3e28c790bee89d8314a04c44411cd58f60467aed18ae5a9adfac4db344b3acf6"


def _rank(value: str) -> bytes:
    return hashlib.sha256(f"{SEED}:{value}".encode()).digest()


def _split() -> tuple[list[V3Case], list[V3Case], dict[str, object]]:
    pool = locked(False)
    used = history() + triangle() + locked(False, sample=True)
    used.extend(c for c in pool if c.case_id in EXPOSED)
    seen = {c.seed_id for c in used if c.seed_id}
    if not all(c.seed_id for c in pool) or Counter(map(group, pool)) != COUNTS:
        raise ValueError("来源或分层不全")
    sizes = Counter(c.seed_id for c in pool)
    # 同层优先独立题，再选同源兄弟最少的旅程，减少与局部诊断交叉。
    buckets: dict[str, list[V3Case]] = {k: [] for k in COUNTS}
    selected: set[str | None] = set()
    for c in sorted(pool, key=lambda c: (sizes[c.seed_id], _rank(c.case_id))):
        if c.seed_id not in seen and c.seed_id not in selected:
            buckets[group(c)].append(c)
            selected.add(c.seed_id)

    # 前十题每类一个。此后选距题库占比缺额最大的类别，不足时自动封顶。
    keys = sorted(COUNTS, key=_rank)
    strata = keys.copy()
    counts = Counter(keys)
    if any(not rows for rows in buckets.values()):
        raise ValueError("未曝光来源无法覆盖十类")
    for i in range(len(keys) + 1, SIZE + 1):
        available = [k for k in keys if counts[k] < len(buckets[k])]
        if not available:
            raise ValueError("独立旅程不足")
        k = max(available, key=lambda k: i * COUNTS[k] - counts[k] * len(pool))
        strata.append(k)
        counts[k] += 1
    queues = {
        k: sorted(bucket[: counts[k]], key=lambda c: _rank(f"order:{c.case_id}"))
        for k, bucket in buckets.items()
    }
    tasks = [queues[k].pop() for k in strata]
    ids = {c.case_id for c in tasks}
    rest = [c for c in pool if c.case_id not in ids]
    return tasks, rest, _verify(tasks, rest, len(seen))


def _verify(tasks: list[V3Case], rest: list[V3Case], n: int) -> dict[str, object]:
    families = {c.seed_id for c in tasks}
    data = dict(
        seed=SEED,
        suite=LOCK_SHA,
        exposed_journeys=n,
        e2e=[c.case_id for c in tasks],
        by_group=dict(Counter(map(group, tasks))),
        local=[c.case_id for c in rest],
        local_related_to_e2e=[c.case_id for c in rest if c.seed_id in families],
    )
    value = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    if value != SPLIT_SHA:
        raise ValueError(f"月测分层变化 {value}")
    return {**data, "sha256": value}


def manifest() -> dict[str, object]:
    return _split()[2]


def draw() -> list[V3Case]:
    return _split()[0]


def local() -> list[V3Case]:
    return _split()[1]


def sample(n: int) -> list[V3Case]:
    if not 1 <= n <= SIZE:
        raise ValueError("样本量须为 1 至 100")
    return draw()[:n]


if __name__ == "__main__":
    print(json.dumps(manifest(), sort_keys=True, indent=2))
