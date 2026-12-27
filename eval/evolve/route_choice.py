"""两次路线查询内，按历史失败学会何时把首尾尝试换成一次获准的改线。"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from backend.domain.itinerary import RouteEstimate
from eval.evolve.draft_detour import EXTRA_WALK_MINUTES, _places
from eval.evolve.draft_recovery import Draft, _edges

type Bucket = tuple[int, int]
type Policy = tuple[Bucket, ...]


def bucket(draft: Draft) -> Bucket | None:
    """只看查询前可见的地点、空档和旧路线。新路段耗时只能在执行后用于判定。"""
    if (
        draft.phase != "initial"
        or draft.authorized is not True
        or len(draft.proposal.items) != 2
        or not draft.slots
        or draft.request.transport != "walk"
        or draft.request.segments
    ):
        return None
    try:
        places = _places(draft, draft.slots[0].place_evidence_id)
        edges = _edges(draft, places)
        if len(edges) != 2 or {e.first for e in edges} != {True, False}:
            return None
        previous = draft.proposal.items[-1].route_evidence_id
        records = [r for r in draft.records if r.evidence_id == previous and r.kind == "route"]
        if len(records) != 1 or not records[0].applicable(draft.request, draft.now):
            return None
        minutes = RouteEstimate.model_validate(records[0].value).minutes
        if not minutes or min(e.minutes for e in edges) <= 0:
            return None
    except (KeyError, ValueError):
        return None
    # 两个反向路段可用同一组坐标估距离，不借用反向路线的时间或费用。
    direct = min(e.grid_metres / e.minutes for e in edges)
    via = sum(e.grid_metres for e in edges) / (minutes + EXTRA_WALK_MINUTES)
    return min(7, int(direct // 20)), min(5, int(via // 20))


def choose(
    draft: Draft, policy: Policy, *, allow_reroute: bool = False, route_locked: bool = False
) -> bool:
    return allow_reroute is True and route_locked is False and bucket(draft) in policy


@dataclass(frozen=True)
class Observation:
    source: int
    key: Bucket | None
    direct: bool
    via: bool


def fit(rows: Sequence[Observation]) -> Policy:
    """每轮只增加一项。已有成功不能丢，同一路网的另外两份初稿也参与比较。"""
    if not rows or set(Counter(r.source for r in rows).values()) != {3}:
        raise ValueError("每个开发来源需三份排程")
    policy: Policy = ()
    for _ in range(6):
        passed: Counter[int] = Counter()
        repairs: dict[Bucket, Counter[int]] = defaultdict(Counter)
        unsafe: set[Bucket] = set()
        for row in rows:
            if row.key in policy:
                passed[row.source] += int(row.via)
                continue
            passed[row.source] += int(row.direct)
            if row.key is None:
                continue
            if row.direct and not row.via:
                unsafe.add(row.key)
            if not row.direct:
                repairs[row.key][row.source] += int(row.via)
        choices = []
        for key, gains in repairs.items():
            if key in unsafe or len(gains) < 5 or sum(g > 0 for g in gains.values()) < 2:
                continue
            stable = sum(passed[s] + g == 3 for s, g in gains.items())
            choices.append((-stable, -sum(gains.values()), key))
        if not choices:
            break
        policy += (min(choices)[2],)
    return policy
