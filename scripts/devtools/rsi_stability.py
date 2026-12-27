"""按来源重放首尾修复和有条件的中间改线。该入口不读真实旅程、不执行线上工具。"""

import json
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from statistics import median
from uuid import UUID

from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import RouteEstimate
from backend.domain.validator import validate_itinerary
from eval.evolve.draft_recovery import DIRECT, Result, recover
from eval.evolve.draft_trials import Runs, Trial, sample
from eval.evolve.walk_world import with_detour
from scripts.devtools.rsi_drafts import Outcomes, changes, check_arm
from scripts.devtools.rsi_pairs import Row

# 529b518 逐来源、逐次抽样的原始通过位，顺序也必须相同。
PREVIOUS_SHA = "47b4a9f68a7e5c20fbff85b15f7d7dbafbc62d0374eb6ed739938e528c0bdd55"
PREVIOUS = range(5900, 6800)
FRESH = range(8000000, 8000900)


def thresholds(before: int, after: int, n: int) -> dict[str, bool]:
    if not 0 <= before <= n or not 0 <= after <= n or n == 0:
        raise ValueError("三份全过计数越界")
    return dict(
        at_least_65=100 * after >= 65 * n,
        at_least_68=100 * after >= 68 * n,
        plus_8pp=100 * (after - before) >= 8 * n,
    )


def verify_insertion(trial: Trial, result: Result, records: list[EvidenceRecord]) -> int:
    """从原活动与实际回执重算时间余量。结果中的通过位不能替代证据。"""
    old = trial.draft.proposal
    before, after = old.items
    items = result.proposal.items
    if len(records) != 2 or len(items) != 3 or result.gaps:
        raise ValueError("新增成功缺少两段路线或有未解决缺口")
    start, museum, end = items
    if (
        old != result.proposal.model_copy(update={"items": old.items})
        or start != before
        or end.model_copy(update={"route_evidence_id": after.route_evidence_id}) != after
        or museum.place_evidence_id != trial.draft.slots[0].place_evidence_id
        or museum.end - museum.start != timedelta(minutes=45)
        or not any(c.code == "must_visit" and c.status == "verified" for c in result.checks)
    ):
        raise ValueError("原活动变化、必去未验证或参观时长不符")
    draft = trial.draft
    evidence = {r.evidence_id: r for r in (*draft.records, *records)}
    route_ids = [r.entity_id for r in evidence.values() if r.kind == "route"]
    if len(evidence) != len(draft.records) + 2 or len(set(route_ids)) != len(route_ids):
        raise ValueError("改线复用原有或重复的路线标识")
    verified = validate_itinerary(
        draft.request,
        result.proposal,
        tuple(evidence[k] for k in result.proposal.evidence_ids()),
        draft.now,
    )
    if verified.checks != result.checks or verified.status == "conflict":
        raise ValueError("回执复验与候选结果不符")
    minutes = 0
    margins = []
    for origin, target, r in zip(items[:-1], items[1:], records, strict=True):
        leg = RouteEstimate.model_validate(r.value)
        if (
            r.data_mode != "synthetic"
            or r.status != "verified"
            or r.request_revision != draft.request.revision
            or r.entity_id != str(leg.route_id)
            or not r.applicable(draft.request, draft.now)
            or not leg.minutes
            or leg.departure != origin.end
            or target.route_evidence_id != r.evidence_id
            or leg.transport != "walk"
            or leg.fare != 0
        ):
            raise ValueError("路线与初稿不匹配")
        minutes += leg.minutes
        margins.append(int((target.start - origin.end).total_seconds() // 60) - leg.minutes)
    # 基准夹具中原直达路线为 60 分钟，不能用更改后的直达时长放宽预算。
    if min(margins) < 5 or minutes > 90:
        raise ValueError("超出绕行预算或没有保留衔接时间")
    return margins[0]


def retry(trial: Trial, *, adaptive: bool, allowed: bool = True) -> tuple[bool, int, int | None]:
    from eval.evolve.draft_detour import detour

    receipts: list[EvidenceRecord] = []

    def quote(src: UUID, dst: UUID, departure: datetime) -> EvidenceRecord:
        receipt = trial.quote(src, dst, departure)
        if receipt is None or len(receipts) >= 2:
            raise ValueError("合成路线缺失或超出两次查询上限")
        receipts.append(receipt)
        return receipt

    result = detour(
        trial.draft, quote, allow_reroute=allowed, route_locked=False, adaptive=adaptive
    )
    if result.queries != len(receipts):
        raise ValueError("查询数与回执不符")
    if not allowed and (result.queries or result.accepted):
        raise ValueError("未获授权时不能重算路线")
    if result.accepted:
        return True, result.queries, verify_insertion(trial, result, receipts)
    if result.proposal != trial.draft.proposal:
        raise ValueError("改线失败未保留原稿")
    return False, result.queries, None


def evaluate(seeds: range) -> dict[str, Row]:
    """原来已通过的逐份原样沿用。额外授权只给未通过的可改线初稿。"""
    sources = [f"walk-{seed}" for seed in seeds]
    enabled = set(sorted(sources, key=lambda k: sha256(k.encode()).digest())[: len(sources) // 2])
    outcomes: dict[str, Outcomes] = {
        name: {} for name in ("baseline", "midpoint", "adaptive", "half_authorized")
    }
    queries: Counter[str] = Counter()
    waits: dict[str, list[int]] = {name: [] for name in outcomes}
    for seed in seeds:
        case, legs = with_detour(seed)
        cid = f"walk-{seed}"
        for results in outcomes.values():
            results[cid] = []
        for i in (1, 2, 3):
            trial = sample(case, i, detour_legs=legs)
            original = recover(trial.draft, trial.quote, DIRECT, budget=2)
            if original.queries != len(original.attempted) or original.queries > 2:
                raise ValueError("原始首尾查询数错误")
            for name, results in outcomes.items():
                success = original.accepted
                queries[name] += original.queries
                if not success and name != "baseline":
                    success, extra, wait = retry(
                        trial,
                        adaptive=name != "midpoint",
                        allowed=name != "half_authorized" or cid in enabled,
                    )
                    queries[name] += extra
                    if wait is not None:
                        waits[name].append(wait)
                results[cid].append(success)

    rows = {}
    for name, values in outcomes.items():
        row: Row = Runs(values, queries[name], ()).summary()
        check_arm(row, set(sources), 2 if name == "baseline" else 4)
        row["arrival_margin_median_min"] = median(waits[name]) if waits[name] else None
        row["by_wins"] = [list(row["wins"].values()).count(i) for i in range(4)]
        rows[name] = row
    for cid in sources:
        expected = outcomes["adaptive" if cid in enabled else "baseline"]
        if outcomes["half_authorized"][cid] != expected[cid]:
            raise ValueError("授权分组改变了同一排程的判定")
    return rows


def timing(seeds: range, before: Outcomes, after: Outcomes) -> Row:
    """判分结束后独立核对模拟路网用时，不能把未查询的路程传给候选。"""
    gaps: list[int] = []
    added: list[int] = []
    over = other = 0
    for seed in seeds:
        scene, legs = with_detour(seed)
        cid = f"walk-{seed}"
        for i, (old, new) in enumerate(zip(before[cid], after[cid], strict=True), 1):
            draft = sample(scene, i).draft
            first, last = draft.proposal.items
            gaps.append((last.start - first.end) // timedelta(minutes=1))
            if old:
                continue
            direct = next(r for r in draft.records if r.evidence_id == last.route_evidence_id)
            original = RouteEstimate.model_validate(direct.value).minutes
            if original != 60:
                raise ValueError("临时直达路线的基准用时变化")
            if new:
                added.append(sum(legs) - original)
            elif sum(legs) > 90:
                over += 1
            else:
                other += 1
    return dict(
        activity_gap_min_max=[min(gaps), max(gaps)],
        recovered=len(added),
        walk_delta_median_min=median(added) if added else None,
        remaining_over_90=over,
        other_failures=other,
    )


def cohort(seeds: range, *, intervals: bool = True) -> Row:
    arms = evaluate(seeds)
    base, mid, adaptive = (arms[k] for k in ("baseline", "midpoint", "adaptive"))
    original = [[int(v) for v in flags] for flags in base["outcomes"].values()]
    digest = sha256(json.dumps(original).encode()).hexdigest()
    if seeds == PREVIOUS and (digest != PREVIOUS_SHA or base["queries"] != 3306):
        raise ValueError("未逐份复现 P-353 基线")
    gain = changes(base["outcomes"], adaptive["outcomes"], intervals=intervals)
    if gain["lost"]:
        raise ValueError("原有成功不得丢失")
    by_wins = Counter(
        base["wins"][k] for k, v in adaptive["wins"].items() if v == 3 and base["wins"][k] != 3
    )
    comparison = changes(mid["outcomes"], adaptive["outcomes"], intervals=intervals)
    return dict(
        seeds=[seeds.start, seeds.stop - 1],
        baseline_sha256=digest,
        timing=timing(seeds, base["outcomes"], adaptive["outcomes"]),
        arms={
            k: {f: v for f, v in r.items() if f not in ("wins", "outcomes")}
            for k, r in arms.items()
        },
        gained_by_previous_wins=[by_wins[i] for i in range(3)],
        extra_queries=adaptive["queries"] - base["queries"],
        improved_drafts=len(gain["gained"]),
        regressions=len(gain["lost"]),
        vs_baseline=gain,
        vs_midpoint=comparison,
        targets=thresholds(base["stable"], adaptive["stable"], len(seeds)),
    )


def audit_stability() -> Row:
    return dict(
        scope="synthetic_authorized_pre_stage",
        decision="offline_only",
        previous=cohort(PREVIOUS),
        fresh=cohort(FRESH),
    )
