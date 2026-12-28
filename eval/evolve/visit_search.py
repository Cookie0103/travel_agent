"""按退役失败类型搜索条件分支。开发区内比较原动作、固定、只救失败、配对保护四组。"""

import json
from collections import Counter
from collections.abc import Iterator
from typing import NamedTuple, get_args

from backend.domain.visit_policy import Action, Condition, VisitProgram, signals
from eval.evolve.commitments import observations
from eval.evolve.visit_replay import Prefix, Result, prefixes, replay

OFF = VisitProgram()
FIXED = VisitProgram(rules=(("named", "register"),), rank=True)
type World = tuple[Prefix, ...]
type Results = tuple[Result, ...]


def _proposals(parent: VisitProgram, world: World, results: Results) -> Iterator[VisitProgram]:
    # 从失败前可见的条件生成一次变动。不枚举地点、题号、用户文本或允许任意代码。
    tags: set[Condition] = set()
    rerank = False
    for x, result in zip(world, results, strict=True):
        if not result.passed:
            tags.update(signals(x.actor, x.text, x.current)[0])
            rerank |= result.exact and not result.covered
    if rerank:
        yield VisitProgram(rules=parent.rules, rank=not parent.rank)
    for tag in sorted(tags):
        rest = tuple(rule for rule in parent.rules if rule[0] != tag)
        for action in sorted(get_args(Action.__value__), key=lambda a: (a != "stop", a)):
            child = VisitProgram(rules=((tag, action), *rest), rank=parent.rank)
            if child != parent:
                yield child


def _order(program: VisitProgram, results: Results) -> tuple[int, int, int]:
    return (
        sum(r.passed for r in results),
        sum(r.exact for r in results),
        -len(program.rules),
    )


def _evaluate(world: World, program: VisitProgram) -> Results:
    return tuple(replay(x, program) for x in world)


def _loss(before: Results, after: Results) -> int:
    return sum(a.passed and not b.passed for a, b in zip(before, after, strict=True))


def evolve(
    world: World, parent: VisitProgram, *, protect: bool, max_rounds: int | None = None
) -> tuple[VisitProgram, list[dict[str, object]]]:
    """首次只看发生过遗漏的前缀，第二次把已成功的前缀也纳入回放、逐个否决退化。"""
    history: list[dict[str, object]] = []
    outcomes = _evaluate(world, parent)
    while max_rounds is None or len(history) < max_rounds:
        best, results = parent, outcomes
        evaluated = vetoed = 0
        for child in _proposals(parent, world, outcomes):
            evaluated += 1
            trial = _evaluate(world, child)
            if protect and _loss(outcomes, trial):
                vetoed += 1
                continue
            if _order(child, trial) > _order(best, results):
                best, results = child, trial
        history.append(
            dict(
                evaluated=evaluated,
                vetoed=vetoed,
                selected=best.model_dump(mode="json"),
                won=_loss(results, outcomes),
                lost=_loss(outcomes, results),
            )
        )
        if best == parent:
            return parent, history
        parent, outcomes = best, results
    return parent, history


def accept(off: Results, fixed: Results, proposal: Results) -> bool:
    """两条基线任一原有成功都不能损失，相对固定版还须有新增成功。"""
    return all(not _loss(base, proposal) and _loss(proposal, base) > 0 for base in (off, fixed))


def _summary(world: World, rows: Results, baseline: Results) -> dict[str, object]:
    kinds = Counter(s.kind for s, r in zip(world, rows, strict=True) if not r.passed)
    return dict(
        probes_passed=sum(
            s.kind != "background" and r.passed for s, r in zip(world, rows, strict=True)
        ),
        failed_by_kind=dict(sorted(kinds.items())),
        rescued_vs_fixed=_loss(rows, baseline),
        lost_vs_fixed=_loss(baseline, rows),
    )


class Search(NamedTuple):
    train: World
    raw: VisitProgram
    candidate: VisitProgram
    initial: list[dict[str, object]]
    screening: list[dict[str, object]]
    checkpoints: list[dict[str, int]]
    stop: str


def _retain(
    train: World, history: list[dict[str, object]]
) -> tuple[VisitProgram, list[dict[str, int]]]:
    """探索可以暂时走差，交给验证的版本必须保住上次保留的每一个成功。"""
    kept = OFF
    before = _evaluate(train, kept)
    checkpoints = []
    for row in history:
        count = row["evaluated"]
        if type(count) is not int or count < 0:
            raise ValueError("候选数量无效")
        if count == 0:
            continue
        proposal = VisitProgram.model_validate(row["selected"])
        after = _evaluate(train, proposal)
        lost = _loss(before, after)
        if not lost and _loss(after, before):
            kept, before = proposal, after
        checkpoints.append(
            dict(
                evaluated=count,
                exploring=sum(r.passed for r in after),
                retained=sum(r.passed for r in before),
                lost=lost,
            )
        )
    return kept, checkpoints


def fit(*, max_rounds: int | None = None) -> Search:
    """两阶段共享有候选的轮数上限。只在反思区搜索，验证区不参与选轮次。"""
    if max_rounds is not None and (type(max_rounds) is not int or max_rounds < 1):
        raise ValueError("搜索轮数应为正整数")
    train = prefixes("reflection")
    errors = tuple(x for x in train if not replay(x, OFF).passed)
    raw, initial = evolve(errors, OFF, protect=False, max_rounds=max_rounds)
    used = sum(r["evaluated"] != 0 for r in initial)
    remaining = None if max_rounds is None else max_rounds - used
    _, screening = evolve(train, raw, protect=True, max_rounds=remaining)
    candidate, checkpoints = _retain(train, initial + screening)
    if screening and not screening[-1]["evaluated"]:
        stop = "no_proposals"
    elif len(checkpoints) == max_rounds:
        stop = "budget"
    else:
        stop = "no_improvement"
    return Search(train, raw, candidate, initial, screening, checkpoints, stop)


def experiment() -> tuple[VisitProgram, dict[str, object]]:
    evidence = observations()
    failures = evidence["all_failed_checks"]
    if not isinstance(failures, dict) or not failures.get("must_visit"):
        raise ValueError("缺少已退役历史故障依据")
    run = fit()
    # 只检验反思集产生的最终一个候选。不根据验证成绩重新选动作或调阈值。
    groups = {}
    passed = True
    for split, world in (("reflection", run.train), ("validation", prefixes("validation"))):
        off, fixed = _evaluate(world, OFF), _evaluate(world, FIXED)
        proposal = _evaluate(world, run.candidate)
        passed &= accept(off, fixed, proposal)
        groups[split] = {
            "sources_with_visit": len({x.source for x in world if x.kind == "omission"}),
            "prefixes": dict(sorted(Counter(x.kind for x in world).items())),
            "probes": sum(x.kind != "background" for x in world),
            "off": _summary(world, off, fixed),
            "fixed": _summary(world, fixed, fixed),
            "search": _summary(world, _evaluate(world, run.raw), fixed),
            "screened": _summary(world, proposal, fixed),
        }
    selected = run.candidate if passed else OFF
    return selected, dict(
        scope="synthetic_patch_and_ranking_replay",
        historical_failed_checks=failures["must_visit"],
        search=run.initial,
        screening=run.screening,
        groups=groups,
        selected=selected.model_dump(mode="json"),
        fallback=not passed,
        approved_for_production=False,
    )


def learn() -> VisitProgram:
    return experiment()[0]


def report() -> dict[str, object]:
    return experiment()[1]


if __name__ == "__main__":
    print(json.dumps(report(), ensure_ascii=False, indent=2))
