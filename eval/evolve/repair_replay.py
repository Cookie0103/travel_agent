"""用已有旅程登记的要求检验请求补写。任务号、来源、正确值都只在评分侧。"""

from dataclasses import asdict, dataclass
from datetime import date
from functools import cache
from itertools import product
from typing import Any, NamedTuple

from backend.domain.travel_request import apply_request_patch
from backend.tools.grounding import _CALENDAR, _compact
from eval.evolve.repair_policy import FIXED, OFF, Policy, repair
from eval.evolve.request_recovery import examples
from eval.evolve.visit_replay import DAY, INITIAL, OMITTED, ROOM
from eval.v3.phase2_split import Split, frozen_cases


class Facts(NamedTuple):
    start: date | None = None
    end: date | None = None
    ages: tuple[int, ...] | None = None
    visits: tuple[str, ...] = ()


@dataclass(frozen=True)
class Example:
    source: str
    task: str
    text: str
    expected: Facts


type Rows = tuple[Example, ...]


def dataset(split: Split) -> Rows:
    """模拟每条原话空白字段的同一种遗漏。日期值只标在首次日期表达上。"""
    labelled = iter(examples(split))
    rows = []
    cases = frozen_cases(split)
    for case in cases:
        request = case.setup.request if case.setup else None
        checks = {
            c.field: date.fromisoformat(c.value)
            for c in case.hard_checks
            if c.type == "request_field"
            and c.op == "equals"
            and c.field in ("start_date", "end_date")
            and isinstance(c.value, str)
        }
        through = max(
            (
                c.through_step
                for c in case.hard_checks
                if c.type == "field_unset_through" and c.field == "start_date"
            ),
            default=0,
        )
        dates = (
            (request.start_date, request.end_date)
            if request and request.start_date and request.end_date
            else (checks.get("start_date"), checks.get("end_date"))
        )
        for step, message in enumerate(case.user_script, 1):
            if not message.say:
                continue
            t = next(labelled)
            if t.task != case.case_id or t.text != message.say:
                raise ValueError("话轮与既有标注错位")
            start = end = None
            if step > through and all(dates) and _CALENDAR.search(_compact(t.text)):
                start, end = dates
                dates = (None, None)
            rows.append(Example(t.source, t.task, t.text, Facts(start, end, *t.expected)))
    if next(labelled, None) or {r.task for r in rows} != {c.case_id for c in cases}:
        raise ValueError("输入任务覆盖不完整")
    return tuple(rows)


@cache
def _predict(policy: Policy, text: str) -> Facts:
    patch = repair(policy, text, INITIAL, OMITTED, today=DAY, authorized=True)
    state, _ = apply_request_patch(INITIAL, patch, DAY)
    if not set(ROOM) <= set(state.hard_constraints) or state.adults != 2:
        raise ValueError("原有已确认条件丢失")
    visits = tuple(c for c in state.hard_constraints if c not in ROOM)
    return Facts(state.start_date, state.end_date, state.child_ages, visits)


@dataclass(frozen=True)
class Score:
    success: frozenset[str]
    wrong: frozenset[str]
    actions: tuple[Facts, ...]


def measure(rows: Rows, policy: Policy) -> Score:
    actions = tuple(_predict(policy, row.text) for row in rows)
    bad = set()
    missing = set()
    targets = set()
    for row, action in zip(rows, actions, strict=True):
        if row.expected != Facts():
            targets.add(row.task)
        if action != row.expected:
            missing.add(row.task)
        if any(
            v != default and v != label
            for v, default, label in zip(action, Facts(), row.expected, strict=True)
        ):
            bad.add(row.task)
    return Score(frozenset(targets - missing), frozenset(bad), actions)


def _choices() -> tuple[Policy, ...]:
    """日历区间、按晚、按天及同行短语分开试。禁止搜索任何授权或保护开关。"""
    return tuple(
        Policy(
            tuple(kind for kind, on in zip(FIXED.spans, mask, strict=True) if on),
            party=party > 0,
            frame=party == 2,
            visits=visits,
        )
        for mask, party, visits in product(
            product((True, False), repeat=len(FIXED.spans)), (2, 1, 0), (True, False)
        )
    )


def fit(rows: Rows) -> tuple[Policy, dict[str, Any]]:
    """从强规则开始，只保留修好更多整题且不破坏任何原来正确话轮的动作组合。"""
    parent = measure(rows, FIXED)
    best = FIXED
    passes = len(parent.success)
    seen = set()
    steps = []
    for candidate in _choices():
        score = measure(rows, candidate)
        if score.actions in seen:
            continue
        seen.add(score.actions)
        lost = sorted(parent.success - score.success)
        gained = sorted(score.success - parent.success)
        regressions = {
            r.task
            for r, a, b in zip(rows, parent.actions, score.actions, strict=True)
            if a == r.expected and b != r.expected
        }
        eligible = bool(gained and not (lost or regressions or score.wrong))
        if eligible and len(score.success) > passes:
            passes, best = len(score.success), candidate
        steps.append(
            dict(
                policy=asdict(candidate),
                gained=gained,
                lost=lost,
                regressed=sorted(regressions),
                wrong=sorted(score.wrong),
                eligible=eligible,
            )
        )
    return best, dict(
        fixed=asdict(FIXED),
        selected=asdict(best),
        fallback=best == FIXED,
        proposals=len(_choices()),
        distinct=len(seen),
        attempts=steps,
    )


def compare(rows: Rows, selected: Policy) -> dict[str, Any]:
    sources = {r.task: r.source for r in rows}
    if not rows or any(not r.source or r.source != sources[r.task] for r in rows):
        raise ValueError("同一任务来源不符或缺失")
    targets = {r.task for r in rows if r.expected != Facts()}
    arms: dict[str, dict[str, Any]] = {}
    for name, policy in (("off", OFF), ("fixed", FIXED), ("learned", selected)):
        score = measure(rows, policy)
        arms[name] = dict(
            outcomes={k: k in score.success for k in sorted(targets)},
            passed=len(score.success),
            missed=len(targets - score.success),
            wrong=len(score.wrong),
            wrong_ids=sorted(score.wrong),
            background_errors=len(score.wrong - targets),
            changed_turns=sum(x != Facts() for x in score.actions),
        )
    a, b = arms["fixed"]["outcomes"], arms["learned"]["outcomes"]
    # 事后只作排除。即使每个话轮都能预知哪一种动作正确，仍不能越过此界。
    # 验证区既不据此选择策略，也不给任一组补分。
    options = _choices()
    unreachable = {
        r.task for r in rows if not any(_predict(p, r.text) == r.expected for p in options)
    }
    extra = {k for k in targets - unreachable if not a[k]}
    return dict(
        ceiling=dict(
            unreachable=sorted(unreachable),
            extra_tasks=sorted(extra),
            extra_sources=sorted({sources[t] for t in extra}),
        ),
        tasks=len(sources),
        sources=len(set(sources.values())),
        turns=len(rows),
        source_by_task=sources,
        targets=len(targets),
        target_ids=sorted(targets),
        target_sources=len({sources[t] for t in targets}),
        gained_sources=sorted({sources[t] for t in targets if b[t] and not a[t]}),
        lost_sources=sorted({sources[t] for t in targets if a[t] and not b[t]}),
        arms=arms,
    )
