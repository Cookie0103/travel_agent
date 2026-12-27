"""P-359 在父程序遗漏的同人数更新上学习可接受的行程背景。仅用于开发回放。"""

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path

from backend.domain.commitments import stated_visits
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.domain.visit_policy import VisitProgram, recover, signals
from eval.evolve import visit_revision, visit_search
from eval.evolve.visit_binding import contexts
from eval.evolve.visit_replay import DAY, prefixes, score
from eval.evolve.visit_revision import Actions, Record, _delta, _memory, expanded
from eval.evolve.visit_search import Results, World


@dataclass(frozen=True)
class Frozen:
    program: VisitProgram
    actions: Actions
    contexts: frozenset[str] = frozenset()


def _decision(
    actor: ConversationRequestPatch, text: str, current: TravelRequest, policy: Frozen
) -> tuple[ConversationRequestPatch, str, frozenset[str]]:
    original = visit_revision.propose(actor, text, current, policy.program, policy.actions)
    if original != actor:
        return original, "parent", frozenset()
    if not visit_revision.eligible_idle(actor, text, current, policy.actions):
        return actor, "inactive_or_veto", frozenset()
    tags, _ = signals(actor, text, current)
    if (
        tags != ("named",)
        or "register" not in policy.actions
        or policy.program.choose(tags) != "register"
    ):
        return actor, "no_named_permission", frozenset()
    roles = contexts(text, current)
    if not roles:
        return actor, "unverified_trip", roles
    if not roles & policy.contexts:
        return actor, "unselected", roles
    patch = visit_revision.checked_registration(actor, text, current, stated_visits(text))
    return patch, "register" if patch != actor else "rejected", roles


def propose(
    actor: ConversationRequestPatch, text: str, current: TravelRequest, policy: Frozen
) -> ConversationRequestPatch:
    """调用方仅在获准的更新工具内使用；仍须执行原服务校验和事务。"""
    return _decision(actor, text, current, policy)[0]


def diagnose(
    actor: ConversationRequestPatch, text: str, current: TravelRequest, policy: Frozen
) -> str:
    return _decision(actor, text, current, policy)[1]


def _evaluate(policy: Frozen, world: World) -> tuple[Results, list[int]]:
    rows = []
    triggered = []
    for i, x in enumerate(world):
        patch, why, _ = _decision(x.actor, x.text, x.current, policy)
        if why == "register":
            triggered.append(i)
        effective, _ = recover(patch, x.text, x.current, DAY, policy.program)
        rows.append(score(x, policy.program, effective))
    return tuple(rows), triggered


def trial(parent: Frozen, world: World) -> tuple[Frozen, list[Record]]:
    """失败前缀提出角色，每轮按实际变化去重，先保全部旧通过，再数不同来源。"""
    history: list[Record] = []
    before, previous = _evaluate(parent, world)
    while True:
        roles = {
            role
            for x, result in zip(world, before, strict=True)
            if not result.passed
            for role in _decision(x.actor, x.text, x.current, parent)[2]
        }
        best = None
        highest = (0, 0)
        seen: set[tuple[int, ...]] = set()
        for role in sorted(roles - parent.contexts):
            child = replace(parent, contexts=parent.contexts | {role})
            after, now = _evaluate(child, world)
            added = tuple(sorted(set(now) - set(previous)))
            if not added or added in seen:
                continue
            seen.add(added)
            gained, lost = _delta(before, after)
            sources = sorted({world[i].source for i in gained})
            attempt: Record = dict(
                parent=sorted(parent.contexts),
                action=role,
                triggered=list(added),
                gained=gained,
                lost=lost,
                gained_sources=sources,
                kept=False,
            )
            history.append(attempt)
            rank = len(sources), len(gained)
            if not lost and rank > highest:
                best, highest = (child, after, now, attempt), rank
        if best is None:
            return parent, history
        parent, before, previous, record = best
        record["kept"] = True


def _train() -> tuple[Frozen, World, list[Record]]:
    search = visit_search.fit()
    world = expanded(search.train)
    actions, _ = visit_revision.trial(search.candidate, world + _memory())
    policy, history = trial(Frozen(search.candidate, actions), world)
    return policy, world, history


def fit() -> Frozen:
    """只运行反思搜索。验证与是否晋级在冻结后独立处理。"""
    return _train()[0]


def _compare(policy: Frozen, world: World) -> Record:
    before, _ = _evaluate(replace(policy, contexts=frozenset()), world)
    after, triggered = _evaluate(policy, world)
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


def report() -> Record:
    policy, world, history = _train()
    params = dict(
        program=policy.program.model_dump(mode="json"),
        actions=sorted(policy.actions),
        contexts=sorted(policy.contexts),
    )
    version = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
    reflection = _compare(policy, world)
    validation_rows = expanded(prefixes("validation"))
    if {x.source for x in world + _memory()} & {x.source for x in validation_rows}:
        raise ValueError("开发分区来源重叠")
    validation = _compare(policy, validation_rows)
    memory = _compare(policy, _memory())
    keep = not memory["lost"] and all(
        r["gained"] and not r["lost"] for r in (reflection, validation)
    )
    return dict(
        scope="injected_context_visit",
        **params,
        candidate_sha256=version,
        implementation_sha256=hashlib.sha256(
            "".join(
                Path(__file__).with_name(f).read_text(encoding="utf-8")
                for f in ("visit_context.py", "visit_binding.py", "visit_revision.py")
            ).encode()
        ).hexdigest(),
        search=history,
        reflection=reflection,
        validation=validation,
        memory=memory,
        decision="keep" if keep else "revert",
        retained_contexts=sorted(policy.contexts) if keep else [],
    )
