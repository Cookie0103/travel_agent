"""在原必去搜索之后，仅从空更新的失败中学习允许哪些事前动作。"""

import hashlib
import json
import re
from dataclasses import replace
from functools import cache
from pathlib import Path

from backend.domain.catalog import Place
from backend.domain.commitments import stated_visits
from backend.domain.place_names import place_name_key
from backend.domain.room_choices import KNOWN_CHOICES, conflicting_room_choices
from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
    city_key,
)
from backend.domain.visit_clause import _NUMBER, _VETO
from backend.domain.visit_policy import VisitProgram, recover, signals
from backend.providers.routes_fixture import load_routes
from backend.tools.grounding import _compact, grounded_fields
from backend.tools.party_clause import _CITY
from data.import_catalog import load_snapshot
from eval.evolve.draft_examples import catalog
from eval.evolve.request_recovery import requires_confirmation
from eval.evolve.visit_replay import DAY, OMITTED, Prefix, prefixes, score
from eval.evolve.visit_search import Results, World, fit

type Actions = frozenset[str]
type Record = dict[str, object]

_ADULTS = re.compile(rf"{_NUMBER}(?:位|名|个)?(?:大人|成人)")


@cache
def _place_cities() -> dict[str, tuple[str, ...]]:
    """用已有六城目录和京都全部可查路站点校对名称，不据此认定已做安排。"""
    cities: dict[str, list[str]] = {}
    endpoints = {key for rate in load_routes()[0] for key in rate.endpoints}
    kyoto = [p for p in load_snapshot() if isinstance(p, Place) and p.place_id in endpoints]
    for place in (*catalog().values(), *kyoto):
        for key in {place_name_key(name) for name in (place.name, *place.aliases)}:
            cities.setdefault(key, []).append(city_key(place.city))
    return {key: tuple(matches) for key, matches in cities.items()}


def _adult_only(actor: ConversationRequestPatch) -> bool:
    return (
        actor.set_fields.model_fields_set == {"adults"}
        and not actor.clear
        and not actor.remove_hard_constraints
        and not actor.explicit_fields
        and not actor.room_preferences
    )


def expanded(world: World) -> World:
    """保留原前缀，包括所有负例。只为原来有成人更新的样例追加一次同人数状态。"""
    return world + tuple(
        replace(x, current=x.current.model_copy(update={"adults": x.actor.set_fields.adults}))
        for x in world
        if _adult_only(x.actor) and x.current.adults != x.actor.set_fields.adults
    )


def _explicit(
    actor: ConversationRequestPatch, text: str, current: TravelRequest
) -> tuple[str, ...]:
    """只接受单一必去分句和已知的行程背景，不摘取任意长句中的局部肯定。"""
    compact = _compact(text)
    if _VETO.search(compact):
        return ()
    values = stated_visits(text)
    cities = {city_key(c) for c in re.findall(_CITY, compact)}
    if current.city:
        cities.add(city_key(current.city))
    if len(values) != 1 or len(cities) > 1:
        return ()
    matches = [
        city
        for city in _place_cities().get(place_name_key(values[0]), ())
        if not cities or city in cities
    ]
    if len(matches) != 1:
        return ()
    for part in re.split(r"[,。;!]", compact):
        if not part or stated_visits(part) == values:
            continue
        if _ADULTS.fullmatch(part) and grounded_fields(
            actor, ("adults",), part, current, today=DAY
        ):
            continue
        # 日期、儿童等背景无法与本次人数补丁同时核实，避免错写另一趟旅程。
        if not re.fullmatch(_CITY, part):
            return ()
    return values


def eligible_idle(
    actor: ConversationRequestPatch, text: str, current: TravelRequest, actions: Actions
) -> bool:
    """仅放行同一版本、同人数、无其他动作或未解释约束的更新。"""
    return not (
        not actions
        or not _adult_only(actor)
        or current.adults != actor.set_fields.adults
        or actor.expected_revision != current.revision
        or current.segments
        or current.soft_constraints
        or set(current.hard_constraints) - KNOWN_CHOICES
        or conflicting_room_choices(current.hard_constraints)
        or requires_confirmation(text)
    )


def propose(
    actor: ConversationRequestPatch,
    text: str,
    current: TravelRequest,
    program: VisitProgram,
    actions: Actions,
) -> ConversationRequestPatch:
    """只变换获准的同人数更新。返回的补丁仍须通过原工具的授权和事务。"""
    if not eligible_idle(actor, text, current, actions):
        return actor
    tags, clause = signals(actor, text, current)
    action = program.choose(tags)
    if (
        action not in actions
        or "deferred" in tags
        or (action, tags) not in (("register", ("named",)), ("isolate", ("pace",)))
    ):
        return actor
    values = _explicit(actor, clause, current)
    if not values:
        return actor
    return checked_registration(actor, text, current, values)


def checked_registration(
    actor: ConversationRequestPatch, text: str, current: TravelRequest, values: tuple[str, ...]
) -> ConversationRequestPatch:
    """仅为已核实的同人数空更新组装补丁，复核原话、字段差和升版次数。"""
    hard = "hard_constraints"
    updated = (*current.hard_constraints, *(f"必去：{n}" for n in values))
    try:
        patch = ConversationRequestPatch.model_validate(
            {
                "expected_revision": actor.expected_revision,
                "set": {"adults": current.adults, hard: updated},
                "explicit_fields": [hard],
            }
        )
        if grounded_fields(patch, (hard,), text, current, today=DAY) != (hard,):
            return actor
        after, changed = apply_request_patch(current, patch, DAY)
    except ValueError:
        return actor
    return patch if changed == {hard} and after.revision == current.revision + 1 else actor


def _evaluate(program: VisitProgram, world: World, actions: Actions) -> tuple[Results, list[int]]:
    results = []
    triggered = []
    for i, x in enumerate(world):
        patch = propose(x.actor, x.text, x.current, program, actions)
        if patch != x.actor:
            triggered.append(i)
        candidate, _ = recover(patch, x.text, x.current, DAY, program)
        results.append(score(x, program, candidate))
    return tuple(results), triggered


def _delta(before: Results, after: Results) -> tuple[list[int], list[int]]:
    gained = []
    lost = []
    for i, (a, b) in enumerate(zip(before, after, strict=True)):
        if b.passed and not a.passed:
            gained.append(i)
        if (a.exact and not b.exact) or (a.covered and not b.covered):
            lost.append(i)
    return gained, lost


def trial(program: VisitProgram, world: World) -> tuple[Actions, list[Record]]:
    """由失败话轮的可见信号逐次扩展父程序。每个改动都重放全部正反例。"""
    actions: Actions = frozenset()
    history: list[Record] = []
    before, _ = _evaluate(program, world, actions)
    while True:
        proposals = {
            program.choose(signals(x.actor, x.text, x.current)[0])
            for x, result in zip(world, before, strict=True)
            if not result.passed
            and _adult_only(x.actor)
            and x.current.adults == x.actor.set_fields.adults
        }
        best = None
        best_score = (0, 0)
        for action in sorted((proposals & {"register", "isolate"}) - actions):
            child = actions | {action}
            after, indices = _evaluate(program, world, child)
            gained, lost = _delta(before, after)
            attempt: Record = dict(
                parent=sorted(actions),
                action=action,
                triggered=indices,
                gained=gained,
                lost=lost,
                kept=False,
            )
            history.append(attempt)
            ranking = len({world[i].source for i in gained}), len(gained)
            if not lost and ranking > best_score:
                best, best_score = (child, after, attempt), ranking
        if best is None:
            return actions, history
        actions, before, kept = best
        kept["kept"] = True


def _compare(program: VisitProgram, world: World, actions: Actions) -> Record:
    before, _ = _evaluate(program, world, frozenset())
    after, triggered = _evaluate(program, world, actions)
    gained, lost = _delta(before, after)
    return dict(
        sources=len({p.source for p in world}),
        samples=len(world),
        source_by_index=[p.source for p in world],
        kind_by_index=[p.kind for p in world],
        before=[r.passed for r in before],
        after=[r.passed for r in after],
        triggered=triggered,
        gained=gained,
        lost=lost,
        gained_sources=sorted({world[i].source for i in gained}),
    )


P356_UTTERANCES = {
    "direct": "两名成人，二条城必去。",
    "pace": "不想太赶，二条城必去。",
    "deferred": "二条城必去，等我确认后再登记。",
}


def _memory() -> World:
    """压缩 P-356 的同一漏填场景。输入不带成败信息或已排地点。"""
    current = TravelRequest(city="京都", adults=2)
    return tuple(
        Prefix(
            "p356-kyoto",
            kind,
            text,
            current,
            OMITTED,
            () if kind == "deferred" else ("必去：二条城",),
            () if kind == "deferred" else ("二条城",),
        )
        for kind, text in P356_UTTERANCES.items()
    )


def experiment() -> tuple[VisitProgram, Actions, Record]:
    parent = fit()
    program = parent.candidate
    train = expanded(parent.train)
    previous = _memory()
    proposed, history = trial(program, train + previous)
    memory = _compare(program, previous, proposed)
    reflection = _compare(program, train, proposed)
    frozen = program.model_dump(mode="json")
    version = hashlib.sha256(
        json.dumps([frozen, sorted(proposed)], sort_keys=True).encode()
    ).hexdigest()
    validation_rows = expanded(prefixes("validation"))
    if {p.source for p in train + previous} & {p.source for p in validation_rows}:
        raise ValueError("开发分区来源重叠")
    validation = _compare(program, validation_rows, proposed)
    keep = not memory["lost"] and all(
        s["gained"] and not s["lost"] for s in (reflection, validation)
    )
    actions = proposed if keep else frozenset()
    result: Record = dict(
        scope="injected_idle_visit",
        program=frozen,
        proposed_actions=sorted(proposed),
        actions=sorted(actions),
        candidate_sha256=version,
        implementation_sha256=hashlib.sha256(
            Path(__file__).read_text(encoding="utf-8").encode()
        ).hexdigest(),
        memory=memory,
        memory_index_start=len(train),
        search=history,
        reflection=reflection,
        validation=validation,
        decision="keep" if keep else "revert",
    )
    return program, actions, result


def report() -> Record:
    return experiment()[2]
