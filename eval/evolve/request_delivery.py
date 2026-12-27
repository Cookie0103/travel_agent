"""同一会话的离线试算。工具回执只决定检查时机，不证明模型写入或草稿交付。"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from backend.domain.choices import TIME_ROLES, identifies_trip_boundary
from backend.domain.commitments import _UNCERTAIN, names
from backend.domain.itinerary import ValidationCheck
from backend.domain.schedule_rules import (
    _CLOCK,
    clock_constraint,
    condition_time,
    must_visit_checks,
)
from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
    invalidated_kinds,
)
from backend.tools.grounding import _compact, grounded_fields, guard_child_ages
from backend.tools.party_clause import _CITY, partial_group
from backend.tools.party_recovery import _REF
from eval.evolve import party
from eval.evolve.request_recovery import (
    BASE,
    DIRECT,
    Policy,
    examples,
    preview,
    requires_confirmation,
)
from eval.evolve.visit_replay import DAY, INITIAL
from eval.v3.phase2_split import Split, frozen_cases

# 与 ObservedTurn 的脱敏输入一致。候选拿不到评分、题号、未来话轮或模型回答。
type Observation = tuple[str, tuple[str, ...]]
_EVENTS = {"update_ok", "update_rejected", "draft_ok", "draft_rejected"}
_ROLES = ("arrival", "departure")
_UNSURE = re.compile(r"假设|大概|原计划|原来|举例|别人|朋友|暂时|先不要|也行|可能|还没")
# 时刻之外只接受行程线索和明确的交通地点，不能把抵达某景点的时间扩成全程边界。
_STATION = rf"(?:{_CITY}(?:市|站|车站|机场)?|[一-龥]{{0,6}}(?:机场|车站|火车站|新干线站))"
_BOUNDARY = {
    role: re.compile(
        rf"(?:我(?:们)?)?(?:{day})?(?:的)?(?:航班|列车|新干线)?"
        rf"(?:从{_STATION})?(?:将|会)?(?:{TIME_ROLES[role]})(?:{_STATION})?(?:时间)?(?:是|为|:)?"
    )
    for role, day in (("arrival", "第一天|首日"), ("departure", "最后一天|末日|最后一日"))
}
_MENTIONS = {
    "ages": re.compile(rf"{_REF}|岁|年龄"),
    "visit": re.compile("必去|一定要去|必须去"),
    **{f"{role}_boundary": re.compile(TIME_ROLES[role]) for role in _ROLES},
}


@dataclass(frozen=True)
class Step:
    turn: int
    outcomes: tuple[str, ...]
    observed: tuple[str, ...]
    actions: tuple[str, ...]
    covered: tuple[str, ...]
    gaps: tuple[str, ...] = ()


@dataclass(frozen=True)
class Delivery:
    steps: tuple[Step, ...]

    @property
    def covered(self) -> set[str]:
        """只表示模拟遗漏时可核对的条件，不给历史会话改分。"""
        return set(self.steps[-1].covered) if self.steps else set()


def draft_gaps(
    request: TravelRequest, draft_revision: int | None, checks: Iterable[ValidationCheck]
) -> set[str]:
    """只认当前请求版本、当前草稿和对应对象的肯定证据。缺项也要报告。"""
    if request.revision != draft_revision:
        return {"stale"}
    results = tuple(checks)

    def verified(code: str, subject: str) -> bool:
        matching = [c.status for c in results if c.code == code and c.subject == subject]
        return bool(matching) and all(s == "verified" for s in matching)

    gaps = set()
    # 用生产校验器生成必去对象的顺序与编号，只取标识，不拿空草稿的状态作证。
    for expected in must_visit_checks(request, []):
        if not verified(expected.code, expected.subject):
            gaps.add("visit")
    for role, day in zip(_ROLES, (request.start_date, request.end_date), strict=True):
        code = f"{role}_boundary"
        conditions = _conditions(request, role)
        if conditions and (
            clock_constraint(request, role) is None
            or any(condition_time(c, role) is None for c in conditions)
            or day is None
            or not verified(code, f"day:{day.isoformat()}")
        ):
            gaps.add(code)
    return gaps


def _conditions(request: TravelRequest, role: str) -> tuple[str, ...]:
    return tuple(
        c
        for c in request.hard_constraints + request.soft_constraints
        if identifies_trip_boundary(c, role)
    )


def _boundaries(text: str) -> dict[str, str]:
    """保留完整的原话分句，包括机场缓冲依据。每天出发时间不能替代抵离时间。"""
    compact = _compact(text)
    if _UNCERTAIN.search(compact) or _UNSURE.search(compact) or requires_confirmation(text):
        return {}
    parts = [s.strip() for s in re.split("[，,。；;！!？?\n]", text)]
    result = {}
    for role in _ROLES:
        clauses = [s for s in parts if identifies_trip_boundary(s, role)]
        if not clauses:
            continue
        if (
            len(clauses) != 1
            or not _BOUNDARY[role].fullmatch(_compact(_CLOCK.sub("", clauses[0])))
            or condition_time(clauses[0], role) is None
        ):
            return {}
        result[f"{role}_boundary"] = clauses[0]
    return result if len(result) == len(_CLOCK.findall(text)) else {}


def _simulate(
    policy: Policy, text: str, current: TravelRequest, protected: frozenset[str]
) -> tuple[TravelRequest, set[str], set[str], frozenset[str]]:
    """只给空缺提出增量。正式字段、完整原话、请求版本及房间约束仍使用项目校验。"""
    ages, visits = preview(policy, text)
    clocks = _boundaries(text)
    seen: set[str] = set()
    blocked = set()
    fields: dict[str, object] = {}
    if ages is not None:
        if current.child_ages != ages:
            seen.add("ages")
            if "child_ages" in protected or current.child_ages is not None:
                blocked.add("ages")
            else:
                fields["child_ages"] = ages

    hard = current.hard_constraints
    if visits:
        hard += tuple(label for label in visits if not names((label,)) <= names(hard))
        if hard != current.hard_constraints:
            seen.add("visit")
    for code, clause in clocks.items():
        role = code.removesuffix("_boundary")
        known = _conditions(current, role)
        if known and all(condition_time(c, role) == condition_time(clause, role) for c in known):
            continue
        seen.add(code)
        if known:
            blocked.add(code)
        else:
            hard += (clause,)
    if "hard_constraints" in protected:
        blocked.update(seen - {"ages"})
    elif hard != current.hard_constraints:
        fields["hard_constraints"] = hard
    if blocked or not fields:
        return current, seen, blocked, frozenset()
    try:
        patch = ConversationRequestPatch.model_validate(
            {"expected_revision": current.revision, "set": fields}
        )
        partial = partial_group(text, current, patch)
        if guard_child_ages(patch, text, current, partial_group=partial) is not patch:
            return current, seen, seen, frozenset()
        if "hard_constraints" in fields and not grounded_fields(
            patch, ("hard_constraints",), text, current, today=DAY
        ):
            return current, seen, seen, frozenset()
        after, changed = apply_request_patch(current, patch, DAY)
    except ValueError:
        return current, seen, seen, frozenset()
    return after, seen, blocked, changed


def trace(
    policy: Policy,
    turns: Iterable[Observation],
    *,
    initial: TravelRequest = INITIAL,
    protected: frozenset[str] = frozenset(),
) -> Delivery:
    """一个调用只接受同一用户的一段旅程。隔离试算不下发写入、保存或确认。"""
    current = initial
    steps = []
    covered: set[str] = set()
    has_draft = False
    draft_revision = None
    for i, (text, events) in enumerate(turns, 1):
        if not set(events) <= _EVENTS:
            raise ValueError("未知的工具回执")
        observed: set[str] = set()
        actions: list[str] = []
        gaps: set[str] = set()
        # 同类动作取最后一次回执。先失败再重试成功与最后失败的含义不同。
        last = {event.split("_")[0]: j for j, event in enumerate(events)}
        update, draft = last.get("update"), last.get("draft")
        rejected = update is not None and events[update] == "update_rejected"
        draft_rejected = draft is not None and events[draft] == "draft_rejected"
        before = current
        clarify = False
        if policy != BASE:
            if rejected or draft_rejected:
                actions.append("respect_rejection")
            # 授权、撤回和明确改口看全句，普通疑义只影响同一分句提到的旧条件。
            clarify = requires_confirmation(text) or any(
                _UNCERTAIN.search(clause) and any(_MENTIONS[k].search(clause) for k in covered)
                for clause in re.split(r"[,。;!]|(?<=\?)", _compact(text))
            )
            if not clarify and not rejected:
                current, observed, blocked, changed = _simulate(policy, text, current, protected)
                clarify = bool(blocked)
                covered.update(observed)
                if changed:
                    actions.append("verify_update" if update is not None else "propose_update")
                    if "hotel_offer" in invalidated_kinds(changed):
                        actions.append("refresh_hotel")
            if clarify or rejected:
                # 未知被拒补丁的字段。丢弃本次试算，不能从旧的虚拟状态复活条件。
                current = initial
                covered.clear()
                draft_revision = None
                if clarify:
                    actions.append("clarify")
        if draft is not None and not draft_rejected:
            has_draft = True
            # 漏调的补写提议一定晚于已发生的动作。发生撤回或拒绝后不能再匹配旧版本。
            if not clarify and not rejected:
                draft_revision = (
                    before.revision if update is None or update > draft else current.revision
                )
        if covered and has_draft and not draft_rejected:
            # 摘要没有草稿正文和校验明细。即使工具成功，缺失检查仍是缺口。
            gaps = draft_gaps(current, draft_revision, ())
            if "stale" in gaps:
                actions.append("revalidate_draft")
            elif draft is not None:
                actions.append("verify_draft")
        steps.append(
            Step(
                i,
                events,
                tuple(sorted(observed)),
                tuple(actions),
                tuple(sorted(covered)),
                tuple(sorted(gaps)),
            )
        )
    return Delivery(tuple(steps))


def _score(split: Split, policy: Policy) -> dict[str, int]:
    """按旅程题整条核验值和最终仍然有效的条件。空回执是注入的统一漏调场景。"""
    rows = examples(split)
    tasks = frozen_cases(split)
    arms = {"base": BASE, "direct": DIRECT, "rsi": policy}
    passed: dict[str, set[str]] = {arm: set() for arm in arms}
    labelled = background_errors = 0
    for task in tasks:
        script = [t for t in rows if t.task == task.case_id]
        expected = set()
        if any(t.expected[0] is not None for t in script):
            expected.add("ages")
        if any(t.expected[1] for t in script):
            expected.add("visit")
        labelled += bool(expected)
        for arm, rule in arms.items():
            result = trace(rule, ((t.text, ()) for t in script))
            exact = all(preview(rule, t.text) == t.expected for t in script)
            if expected and exact and result.covered == expected:
                passed[arm].add(task.case_id)
            if not expected and arm == "rsi" and (not exact or result.covered):
                background_errors += 1
    gained = passed["rsi"] - passed["direct"]
    return dict(
        tasks=len(tasks),
        turns=len(rows),
        labelled_tasks=labelled,
        natural_clock_tasks=len({t.task for t in rows if _boundaries(t.text)}),
        background_errors=background_errors,
        base=len(passed["base"]),
        direct=len(passed["direct"]),
        rsi=len(passed["rsi"]),
        gained=len(gained),
        lost=len(passed["direct"] - passed["rsi"]),
        gained_sources=len({t.source for t in rows if t.task in gained}),
    )


def report(policy: Policy) -> dict[str, dict[str, int]]:
    """分开报告自然脚本上的模拟遗漏和构造故障。不接入真实会话分数。"""
    controls = [
        x.text
        for split in ("reflection", "validation")
        for x in party.examples(split)
        if x.family == "counterexample"
    ]
    errors = sum("ages" in trace(policy, [(text, ())]).covered for text in controls)
    return {
        "reflection": _score("reflection", policy),
        "validation": _score("validation", policy),
        "controls": {"cases": len(controls), "errors": errors},
    }
