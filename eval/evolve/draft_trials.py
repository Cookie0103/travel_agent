"""固定的合成初稿漏项试验。路线和地点来自既有步行开发世界，三次独立抽取初稿时间。"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from random import Random
from uuid import UUID, uuid5

from backend.domain.evidence import EvidenceRecord, evidence_conditions
from backend.domain.itinerary import ProposedItem, RouteEstimate
from eval.evolve.draft_recovery import (
    DIRECT,
    OFF,
    WIDEST,
    Draft,
    Evaluate,
    Quote,
    Strategy,
    prepare,
)
from eval.evolve.request_delivery import _simulate
from eval.evolve.request_recovery import DIRECT as WRITE
from eval.evolve.walk_world import Gaps, WalkCase, development
from eval.rules.scenarios import FIRST, TODAY, Trip, _place, _when


@dataclass(frozen=True)
class Trial:
    draft: Draft
    quote: Quote


def sample(case: WalkCase, repeat: int, *, detour_legs: Gaps | None = None) -> Trial:
    # 同一旅程同一用户和路网。只改变原有两项的时刻，不能从时刻倒推真实路程。
    rng = Random(f"initial-draft/{case.scene.seed}/{repeat}")
    before, after = (rng.randrange(10, 61, 5) for _ in range(2))
    trip = Trip(end_date=FIRST, hard_constraints=("第一天9点抵达", "最后一天18点离开"))
    req, seen, blocked, _ = _simulate(WRITE, "青空博物馆必去。", trip.request, frozenset())
    if blocked or seen != {"visit"}:
        raise ValueError("未登记必去要求")
    trip.request = req
    # 步行世界第一个候选为必去场馆。两条原有路线分别是 A→馆和馆→B。
    # 原稿顺序 B→A，只允许增添首尾一段，原有时刻与中间路线原样保留。
    a, b, museum, _ = case.points
    trip.add(1, FIRST, 9 * 60 + 45 + before, place=_place(1, latitude=b[0], longitude=b[1]))
    trip.add(2, FIRST, 16 * 60 - after, place=_place(2, latitude=a[0], longitude=a[1]), route=60)
    place = _place(
        3, name="青空博物馆", latitude=museum[0], longitude=museum[1], opening_hours="09:00-18:00"
    )
    ref = trip._store(place.place_id, "place", UUID(int=4), place.model_dump(mode="json"))
    slots = tuple(
        ProposedItem(place_evidence_id=ref, start=_when(FIRST, start), end=_when(FIRST, start + 45))
        for start in (9 * 60, 16 * 60 + 45)
    )
    proposal = trip.proposal()
    draft = Draft(
        req, proposal, tuple(trip.evidence.values()), slots, TODAY, phase="initial", authorized=True
    )
    first, last = proposal.items
    legs = {(last.place_evidence_id, ref): 0, (ref, first.place_evidence_id): 1}

    if detour_legs is not None:
        legs[first.place_evidence_id, ref] = 2
        legs[ref, last.place_evidence_id] = 3

    def quote(src: UUID, dst: UUID, departure: datetime) -> EvidenceRecord | None:
        index = legs[src, dst]
        if index < 2:
            minutes = case.scene.observe(0, index)
        elif detour_legs is not None:
            minutes = detour_legs[index - 2]
        else:
            return None
        if minutes is None:
            return None
        key = UUID(int=200 + index)
        if index == 0 and departure != last.end:
            # 同一末段在新时刻的复查必须有独立回执，沿用旧时刻会破坏证据链。
            key = uuid5(key, departure.isoformat())
        route = RouteEstimate(
            route_id=key,
            from_place_id=trip.evidence[src].entity_id,
            to_place_id=trip.evidence[dst].entity_id,
            departure=departure,
            minutes=minutes,
            transport="walk",
            confidence="estimate",
            fare=Decimal(0),
        )
        return EvidenceRecord(
            evidence_id=key,
            entity_id=str(key),
            field_path="route",
            kind="route",
            value=route.model_dump(mode="json"),
            conditions=evidence_conditions(req, "route"),
            request_revision=req.revision,
            provider="synthetic",
            source_ref="walk_world",
            content_version="1",
            retrieved_at=TODAY,
            valid_until=TODAY + timedelta(days=1),
            data_mode="synthetic",
        )

    return Trial(draft, quote)


@dataclass(frozen=True)
class Runs:
    outcomes: dict[str, list[bool]]
    queries: int
    attempts: tuple[tuple[bool, ...], ...]

    @property
    def wins(self) -> dict[str, int]:
        return {cid: sum(values) for cid, values in self.outcomes.items()}

    @property
    def counts(self) -> tuple[int, int, int]:
        w = self.wins.values()
        return sum(w), sum(k > 0 for k in w), sum(k == 3 for k in w)

    def summary(self) -> dict[str, object]:
        n = len(self.wins)
        success, hits, stable = self.counts
        return dict(
            journeys=n,
            trials=3 * n,
            success=success,
            hits=hits,
            stable=stable,
            pass_at_1=success / (3 * n),
            pass_at_3=hits / n,
            pass_power_3=stable / n,
            wins=self.wins,
            outcomes=self.outcomes,
            queries=self.queries,
        )


type Group = dict[str, tuple[Evaluate, ...]]


def _group(cases: tuple[WalkCase, ...]) -> Group:
    def init(c: WalkCase, i: int) -> Evaluate:
        trial = sample(c, i)
        return prepare(trial.draft, trial.quote)

    data = {f"walk-{c.scene.seed}": tuple(init(c, i) for i in (1, 2, 3)) for c in cases}
    if len(data) != len(cases) or not data:
        raise ValueError("合成路网来源重复或缺失")
    return data


def _run(group: Group, strategy: Strategy, budget: int = 1) -> Runs:
    outcomes: dict[str, list[bool]] = {}
    queries = 0
    attempts = []
    for key, trials in group.items():
        if len(trials) != 3:
            raise ValueError("每条合成旅程必须恰有三份初稿")
        outcomes[key] = []
        for trial in trials:
            result = trial(strategy, budget)
            outcomes[key].append(result.accepted)
            queries += result.queries
            attempts.append(result.attempted)
    return Runs(outcomes, queries, tuple(attempts))


def _fit(group: Group) -> tuple[Strategy, Strategy, list[dict[str, object]]]:
    """只在反思区比较查路顺序。三指标均不下降才保留，再按单次、首次、全过排序。"""
    parent = _run(group, DIRECT)
    candidates = (
        WIDEST,
        Strategy("nearest"),
        *(Strategy("pace", reserve=m) for m in (3, 6, 9)),
        *(Strategy("margin", metres_per_minute=s) for s in (40, 60, 80)),
        *(Strategy("grid", reserve=m) for m in (0, 3, 6, 9)),
    )
    selected, best = DIRECT, parent.counts
    raw, raw_best = DIRECT, parent.counts
    seen = {parent.attempts}
    steps = []
    targets = {k for k, w in parent.wins.items() if w < 3}
    protected = {k for k, w in parent.wins.items() if w > 0}
    for candidate in candidates:
        result = _run(group, candidate)
        duplicate = result.attempts in seen
        seen.add(result.attempts)
        fixed = sorted(
            k
            for k in targets
            if any(
                new and not old
                for old, new in zip(parent.outcomes[k], result.outcomes[k], strict=True)
            )
        )
        lost = sorted(
            k
            for k in protected
            if any(
                old and not new
                for old, new in zip(parent.outcomes[k], result.outcomes[k], strict=True)
            )
        )
        counts = result.counts
        vetoes = []
        if duplicate:
            vetoes.append("duplicate_actions")
        if any(x < y for x, y in zip(counts, parent.counts, strict=True)):
            vetoes.append("metric_regression")
        if not vetoes and counts > raw_best:
            raw, raw_best = candidate, counts
        if lost:
            vetoes.append("lost_success")
        if counts <= parent.counts:
            vetoes.append("no_improvement")
        if not vetoes and counts > best:
            selected, best = candidate, counts
        steps.append(
            dict(
                parent=asdict(DIRECT),
                proposal=asdict(candidate),
                targets=len(targets),
                protected=len(protected),
                improved=fixed,
                regressed=lost,
                counts=list(counts),
                vetoes=vetoes,
            )
        )
    return selected, raw, steps


def _compare(group: Group, selected: Strategy, raw: Strategy) -> dict[str, object]:
    arms = {
        "off": (OFF, 1),
        "widest": (WIDEST, 1),
        "direct": (DIRECT, 1),
        "rsi": (selected, 1),
        "raw": (raw, 1),
        "raw_two": (raw, 2),
        "direct_two": (DIRECT, 2),
        "rsi_two": (selected, 2),
    }
    return {
        name: _run(group, strategy, budget).summary() for name, (strategy, budget) in arms.items()
    }


def experiment() -> dict[str, object]:
    # 仅使用原有步行开发生成器。按整个来源切分，三份排程不得跨组。
    cases = development()
    cut = len(cases) // 2
    train = _group(cases[:cut])
    selected, raw, steps = _fit(train)
    reflection = _compare(train, selected, raw)
    del train
    validation = _group(cases[cut:])
    if {c.scene.seed for c in cases[:cut]} & {c.scene.seed for c in cases[cut:]}:
        raise ValueError("反思与验证来源重叠")
    return dict(
        scope="synthetic_pre_stage_recovery",
        search=dict(
            selected=asdict(selected), raw=asdict(raw), fallback=selected == DIRECT, attempts=steps
        ),
        reflection=reflection,
        validation=_compare(validation, selected, raw),
    )
