"""从失败轨迹的可见状态迭代搜索局改动作程序。只产生数据，不加载模型代码或写入产品。"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from random import Random
from typing import get_args
from uuid import UUID

from backend.domain.edit_recovery import (
    Action,
    Program,
    Result,
    Rule,
    eligible_window,
    recover,
)
from backend.domain.itinerary import RouteLeg
from backend.domain.plans import DraftEditStage, UpdateItem
from backend.domain.travel_request import TravelRequest
from eval.evolve.edit_world import Scenario, original, venue, verify

MANUAL = Program(rules=(("drift", "anchor"), ("cached", "reuse"), ("need", "both")))
BASE = Program()
KEYS = (UUID(int=8), UUID(int=9))


@dataclass(frozen=True)
class Failure:
    scene: Scenario
    # 0 未查、1 已查但丢引用、2 已正确引用。
    receipts: tuple[int, int]
    drift: str
    refresh: tuple[int, int] | None = None


@dataclass(frozen=True)
class Trial:
    result: Result
    passed: bool

    @property
    def calls(self) -> int:
        return sum(a in {"inbound", "outbound", "both"} for _, a in self.result.steps)


def failures(seed: int, size: int, *, reverse: bool = False) -> tuple[Failure, ...]:
    """独立开发夹具，按旧轨迹中见过的丢备注、错时段和路线失配重建，不冒充原日志。"""
    rng = Random(seed)
    rows = []
    for i in range(size):
        gaps = rng.sample(range(15, 61, 5), 2)
        legs = tuple(rng.randrange(8, 47) for _ in range(2))
        if reverse:
            legs = tuple(5 if g == min(gaps) else g + 5 for g in gaps)
        scene = Scenario(
            seed + i,
            ("大阪", "京都")[i % 2] if seed == 0 else ("奈良", "札幌", "東京")[i % 3],
            (gaps[0], gaps[1]),
            ((legs[0], legs[1]),),
            ("closed", "locked", "missing")[i % 3] if i % 7 == 0 else "",
        )
        receipts = (rng.randrange(3), rng.randrange(3))
        drift = rng.choice(("time", "note", "")) if receipts != (2, 2) else "note"
        rows.append(Failure(scene, receipts, drift))
    return tuple(rows)


async def replay(failure: Failure, program: Program) -> Trial:
    scene = failure.scene
    before = original(scene)
    left, target, right = before.items
    desired = target.proposed().model_copy(update={"place_evidence_id": UUID(int=4)})
    if failure.drift == "time":
        desired = desired.model_copy(update={"end": target.end + timedelta(minutes=10)})
    if failure.drift == "note":
        desired = desired.model_copy(update={"note": "未经允许新增备注"})
    observed: dict[int, int] = {}

    def observe(i: int) -> UUID | None:
        minutes = scene.observe(0, i)
        if minutes is None or minutes > scene.gaps[i]:
            return None
        observed[i] = minutes
        return KEYS[i]

    def receipt(i: int) -> UUID | None:
        return observe(i) if failure.receipts[i] else None

    cached = (receipt(0), receipt(1))
    bound = (
        cached[0] if failure.receipts[0] == 2 else None,
        cached[1] if failure.receipts[1] == 2 else None,
    )
    change = DraftEditStage(
        kind="draft_edit",
        draft_id=UUID(int=10),
        expected_revision=1,
        operation=UpdateItem(
            op="update",
            item_id=target.item_id,
            item=desired.model_copy(update={"route_evidence_id": bound[0]}),
        ),
        next_route_evidence_id=bound[1],
    )
    late = any(
        failure.receipts[i]
        and (duration := scene.observe(0, i)) is not None
        and duration > scene.gaps[i]
        for i in range(2)
    )
    text = "只把第一天上午的景点换成合成地点4。保留原时段和备注，其他都不动。只去这家。"
    request = TravelRequest(
        city=scene.city,
        start_date=target.start.date(),
        end_date=target.end.date(),
        transport="walk",
        revision=1,
    )
    facts = {k: venue(scene, k, target.start) for k in (UUID(int=i) for i in range(1, 5))}
    base = eligible_window(text, request, before, facts, change)
    if base is None:
        return Trial(Result(None, (), 0), False)
    window = replace(
        base, bound=bound, cached=cached, late=late, variable=failure.refresh is not None
    )
    legs = window.legs()

    async def lookup(selected: tuple[RouteLeg, ...]) -> tuple[UUID | None, ...]:
        nonlocal scene
        if failure.refresh is not None:
            scene = replace(scene, legs=(failure.refresh,))
        return tuple(observe(legs.index(leg)) for leg in selected)

    result = await recover(program, window, lookup)
    passed = bool(
        result.patch
        and len(observed) == 2
        and verify(scene, before, 0, observed, "walk", patch=result.patch, instruction=text)
    )
    return Trial(result, passed)


@dataclass(frozen=True)
class Score:
    successes: frozenset[int]
    legs: int
    calls: int
    worst: int

    def summary(self, base: "Score") -> dict[str, int]:
        return {
            "passed": len(self.successes),
            "wins": len(self.successes - base.successes),
            "losses": len(base.successes - self.successes),
            "legs": self.legs,
            "calls": self.calls,
            "max_calls": self.worst,
        }

    def rank(self) -> tuple[int, int, int, int]:
        # 优先实际恢复数，同分时先减少等待，再节省查询条数。
        return (-len(self.successes), self.worst, self.calls, self.legs)


def score(rows: list[Trial]) -> Score:
    return Score(
        frozenset(i for i, row in enumerate(rows) if row.passed),
        sum(r.result.queries for r in rows),
        sum(r.calls for r in rows),
        max(r.calls for r in rows),
    )


def proposals(parent: Program, rows: Iterable[Trial]) -> Iterable[Program]:
    """从实际停下或发生额外查询的轨迹提取条件，重排优先级、替换动作或新增分支。"""
    states = {
        state
        for trial in rows
        if not trial.passed or trial.result.queries
        for state, _ in trial.result.steps
    }
    seen = {parent}
    for condition in sorted({signal for state in states for signal in state.signals()}):
        for action in get_args(Action.__value__):
            rule: Rule = (condition, action)
            candidate = Program(rules=(rule, *(r for r in parent.rules if r[0] != condition)))
            if candidate not in seen and any(
                candidate.choose(s) != parent.choose(s) for s in states
            ):
                seen.add(candidate)
                yield candidate


def version(program: Program) -> str:
    return sha256(program.model_dump_json().encode()).hexdigest()[:16]


async def evaluate(program: Program, examples: tuple[Failure, ...]) -> list[Trial]:
    return [await replay(x, program) for x in examples]


async def evolve(
    examples: tuple[Failure, ...], start: Program = BASE
) -> tuple[Program, list[dict[str, object]]]:
    parent = start
    history: list[dict[str, object]] = []
    rows = await evaluate(parent, examples)
    for _ in range(7):
        previous = score(rows)
        best, best_score, best_rows = parent, previous, rows
        rejected = []
        for child in proposals(parent, rows):
            trials = await evaluate(child, examples)
            new = score(trials)
            loss = previous.successes - new.successes
            rejected.append(
                {
                    "id": version(child),
                    "mutation": child.rules[0],
                    "lost": sorted(loss),
                    "metrics": new.summary(previous),
                }
            )
            if not loss and new.rank() < best_score.rank():
                best, best_score, best_rows = child, new, trials
        history.append(
            {
                "parent": version(parent),
                "selected": version(best),
                "rules": best.rules,
                "support": [
                    i for i, (x, y) in enumerate(zip(rows, best_rows, strict=True)) if x != y
                ],
                "metrics": best_score.summary(previous),
                "rejected": [d for d in rejected if d["id"] != version(best)],
            }
        )
        if best == parent:
            break
        parent, rows = best, best_rows
    return parent, history


def changing(seed: int, n: int) -> tuple[Failure, ...]:
    """供应商有变化能力，不能预知是否真的好转。两条样本共享观测，未来一好一坏。"""
    return tuple(
        replace(x, scene=replace(x.scene, fault=""), receipts=(1, 1), refresh=future)
        for x in failures(seed, n, reverse=True)
        for future in ((8, 9), x.scene.legs[0])
    )


async def experiment() -> dict[str, object]:
    train = failures(0, 72)
    first, history = await evolve(train)
    learned, updates = await evolve(train + changing(6000, 12), first)
    audit = failures(4100, 96)
    stress = failures(5100, 36, reverse=True)
    groups = {}
    champion = learned
    for name, examples in (
        ("development", train),
        ("validation", audit),
        ("opposite_delay", stress),
        ("unseen_fixed", failures(7000, 96)),
        ("unseen_change", changing(8000, 18)),
    ):
        reference = score(await evaluate(MANUAL, examples))
        groups[name] = {
            key: score(await evaluate(program, examples)).summary(reference)
            for key, program in (
                ("no_recovery", BASE),
                ("manual", MANUAL),
                ("v2", first),
                ("search", learned),
            )
        }
        measured = groups[name]["search"]
        if name != "development" and (
            measured["losses"]
            or measured["legs"] > reference.legs
            or measured["calls"] > reference.calls
            or measured["max_calls"] > reference.worst
        ):
            champion = MANUAL
    return {
        "protocol": "edit-program-v3",
        "correction": updates,
        "manual": MANUAL.rules,
        "search": learned.rules,
        "generations": history,
        "groups": groups,
        "fallback": champion == MANUAL,
        "approved_for_production": False,
    }
