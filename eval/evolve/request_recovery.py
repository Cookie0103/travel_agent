"""在反思区比较整条请求。候选只能对同一补丁补齐用户已经明确的条件。"""

import re
from dataclasses import dataclass
from functools import cache

from backend.domain.commitments import stated_visits
from backend.domain.room_choices import preserve_unmentioned_room_choices
from backend.domain.travel_request import apply_request_patch
from backend.domain.visit_policy import _DEFER, VisitProgram, recover
from backend.tools.grounding import (
    _CALENDAR,
    _compact,
    grounded_fields,
    reconcile_pace,
    reconcile_visits,
)
from backend.tools.party_clause import _CITY, partial_group
from backend.tools.party_recovery import (
    _REF,
    _WITH_AGE,
    Action,
    _clauses,
    recover_party,
    supported_child_ages,
)
from eval.evolve import party, visit_search
from eval.evolve.commitments import VISITS
from eval.evolve.visit_replay import DAY, INITIAL, OMITTED, ROOM
from eval.v3.phase2_split import Split, frozen_cases


@dataclass(frozen=True)
class Policy:
    party_actions: tuple[Action, ...] = ()
    visits: VisitProgram = visit_search.OFF
    frame: bool = False


BASE = Policy()
RULE = Policy(("no_children",), visit_search.FIXED)
# 更强的固定对照：直接开完现有的同行动作，不让搜索仅靠多启用一个现成动作胜出。
DIRECT = Policy(("no_children", "age_reply", "age_in_trip"), visit_search.FIXED)
type Fields = tuple[tuple[int, ...] | None, tuple[str, ...]]


_RETRACT = re.compile(
    r"看情况|再决定|不带了|先不|暂不|别记|有误|错了|说错|填错|更正|作废|撤回|待确认|"
    r"取消|放弃|不去|不用去|别去|不要去|改成|改为|改到|换成|撤销|不再|算了|先别|暂缓|"
    r"清除|清空|删除|删掉|去掉|重置|只是备选|(?:别|不要|不许)[^,。;!]{0,6}(?:记|登|写|录入)|"
    r"(?:不必|不要|不用|别|不)(?:记|登|写|排|安排|加|保存)|不一定|未必|不是|不对|"
    r"没(?:定|确定|确认|想好)|(?:尚未|未|不)确定|未定|待定|未知|不清楚|等我确认|晚点再定"
)


def requires_confirmation(text: str) -> bool:
    """同一轮的否定、暂缓或改口优先于局部肯定，两种策略共用。"""
    compact = _compact(text)
    return bool(_RETRACT.search(compact) or _DEFER.search(compact))


def _frame(text: str) -> str:
    """只剥离已识别的日期前缀和目的地后缀。整句否决优先，不能截取条件句。"""
    clauses = _clauses(text)
    if len(re.findall(_REF, "".join(clauses))) != 1:
        return text
    for clause in clauses:
        if any(other and other != clause and not stated_visits(other) for other in clauses):
            continue
        phrase = _WITH_AGE.search(clause)
        if not phrase:
            continue
        left, right = clause[: phrase.start()], clause[phrase.end() :]
        if (not left or _CALENDAR.fullmatch(left)) and (
            not right or re.fullmatch(rf"去{_CITY}", right)
        ):
            return phrase[0]
    return text


def preview(policy: Policy, text: str) -> Fields:
    """同一初始状态、同一注入补丁，只评估两个空字段。不会提交或调用模型。"""
    if requires_confirmation(text):
        return None, ()
    actor = reconcile_visits(reconcile_pace(OMITTED, text, INITIAL), text, INITIAL)
    partial = partial_group(text, INITIAL, OMITTED)
    patch, _ = recover_party(
        actor,
        _frame(text) if policy.frame else text,
        INITIAL,
        () if partial else policy.party_actions,
        today=DAY,
    )
    # 原话独立校验，分句不得覆盖整组人数、第二名儿童或不确定年龄。
    ages = patch.set_fields.child_ages
    if ages and not supported_child_ages(ages, text):
        patch = actor
    patch, _ = recover(patch, text, INITIAL, DAY, policy.visits)
    if "hard_constraints" in patch.explicit_fields and "hard_constraints" not in grounded_fields(
        patch, patch.explicit_fields, text, INITIAL, today=DAY
    ):
        raise ValueError("写入没有用户依据")
    merged = preserve_unmentioned_room_choices(ROOM, patch.set_fields.hard_constraints)
    fields = patch.set_fields.model_copy(update={"hard_constraints": merged})
    state = apply_request_patch(INITIAL, patch.model_copy(update={"set_fields": fields}), DAY)[0]
    if not set(ROOM) <= set(state.hard_constraints):
        raise ValueError("丢失房型")
    return state.child_ages, tuple(c for c in state.hard_constraints if c not in ROOM)


@dataclass(frozen=True)
class Turn:
    source: str
    task: str
    text: str
    expected: Fields


def examples(split: Split) -> list[Turn]:
    labels = party.LABELS if split == "reflection" else party.VALIDATION
    result = []
    for case in frozen_cases(split):
        if not case.seed_id:
            raise ValueError("缺少来源")
        for i, turn in enumerate(case.user_script):
            if turn.say:
                visits = VISITS.get(case.case_id, ()) if i == 0 else ()
                expected = labels.get((case.case_id, i)), tuple(f"必去：{v}" for v in visits)
                result.append(Turn(case.seed_id, case.case_id, turn.say, expected))
    return result


@cache
def previous() -> Policy:
    selected = party.select(party.search(party.examples("reflection")))
    if selected.stage != "on_update":
        raise ValueError("执行时机变化")
    return Policy(selected.actions, visit_search.fit().candidate)


@dataclass(frozen=True)
class Attempt:
    """先登记父版仍失败和已正确的整题，再核对候选实际修复和退化。"""

    parent: Policy
    proposal: Policy
    targets: tuple[str, ...]
    protected: tuple[str, ...]
    fixed: tuple[str, ...]
    remaining: tuple[str, ...]
    regressed: tuple[str, ...]
    vetoes: tuple[str, ...]

    @property
    def accepted(self) -> bool:
        return not self.vetoes


def missed_tasks(rows: list[Turn], states: list[Fields]) -> set[str]:
    return {t.task for t, v in zip(rows, states, strict=True) if v != t.expected}


@cache
def fit() -> tuple[Policy, tuple[Attempt, ...]]:
    """只看反思区。候选有界去重，整题严格改善且不破坏任一已有正确更新才替换父版。"""
    parent = previous()
    rows = examples("reflection")
    controls = [x.text for x in party.examples("reflection") if x.family == "counterexample"]
    states = [preview(parent, t.text) for t in rows]
    tasks = {t.task for t in rows}
    history = []
    for actions in dict.fromkeys((parent.party_actions, DIRECT.party_actions)):
        child = Policy(actions, parent.visits, frame=True)
        if child == parent:
            continue
        targets = missed_tasks(rows, states)
        protected = tasks - targets
        trial = [preview(child, t.text) for t in rows]
        errors = missed_tasks(rows, trial)
        vetoes = []
        if any(preview(child, text)[0] is not None for text in controls):
            vetoes.append("counterexample")
        if any(
            new != old and new != t.expected
            for old, new, t in zip(states, trial, rows, strict=True)
        ):
            vetoes.append("incorrect_change")
        if not errors < targets:
            vetoes.append("no_strict_improvement")
        step = Attempt(
            parent,
            child,
            tuple(sorted(targets)),
            tuple(sorted(protected)),
            tuple(sorted(targets - errors)),
            tuple(sorted(targets & errors)),
            tuple(sorted(protected & errors)),
            tuple(vetoes),
        )
        history.append(step)
        if step.accepted:
            parent, states = child, trial
    return parent, tuple(history)


def propose() -> Policy:
    return fit()[0]
