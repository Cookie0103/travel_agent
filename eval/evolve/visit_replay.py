"""反思和验证分开构造相同前缀，重放真实约束合并与候选排序。所有模型补丁均为注入。"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from backend.domain.commitments import prioritize
from backend.domain.room_choices import preserve_unmentioned_room_choices
from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)
from backend.domain.visit_policy import VisitProgram, recover
from backend.tools.grounding import grounded_fields
from eval.evolve.commitments import VISITS
from eval.v3.phase2_split import Split, frozen_cases

DAY = date(2026, 10, 24)
ROOM = ("房型：禁烟",)
INITIAL = TravelRequest(hard_constraints=ROOM)
OMITTED = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": 2}})


@dataclass(frozen=True)
class Prefix:
    source: str
    kind: str
    text: str
    current: TravelRequest
    actor: ConversationRequestPatch
    expected: tuple[str, ...]
    targets: tuple[str, ...] = ()


def _removed(label: str, *values: str) -> ConversationRequestPatch:
    return ConversationRequestPatch.model_validate(
        {
            "expected_revision": 1,
            "set": {"hard_constraints": values},
            "explicit_fields": ["hard_constraints"],
            "remove_hard_constraints": [label],
        }
    )


def _variants(source: str, target: str, split: Split) -> Iterator[Prefix]:
    validation = split == "validation"
    label = f"必去：{target}"
    expected = (*ROOM, label)
    current = TravelRequest(revision=1, hard_constraints=expected)
    paced = f"{target}必须去，不想走太多路。" if validation else f"不想太赶，{target}必去。"
    yield Prefix(source, "pace", paced, INITIAL, OMITTED, expected, (target,))
    hotel = "仅调整住宿，行程不变。" if validation else "只换酒店，景点不变。"
    yield Prefix(source, "hotel", hotel, current, _removed(label), expected)
    cancel = f"{target}不去了。" if validation else f"取消{target}。"
    yield Prefix(source, "echo", cancel, current, _removed(label, label), ROOM)
    # 正确的用户撤回、条件句及引用不能被“抢救”。这些反例不参与第一轮召回搜索。
    yield Prefix(source, "cancel", cancel, current, _removed(label), ROOM)
    later = "仅供参考" if validation else "等我确认再登记"
    for kind, text in (
        ("defer", f"{target}必去，{later}。"),
        ("quoted", f"朋友说，{target}必去。"),
        ("conditional", f"如果天气好，{target}必去。"),
        ("negated", f"不是{target}必去。"),
    ):
        yield Prefix(source, kind, text, INITIAL, OMITTED, ROOM)


def prefixes(split: Split) -> tuple[Prefix, ...]:
    examples = []
    for case in frozen_cases(split):
        if not case.seed_id:
            raise ValueError("缺少同源旅程标识")
        for i, turn in enumerate(case.user_script):
            if not turn.say:
                continue
            targets = VISITS.get(case.case_id, ()) if i == 0 else ()
            expected = (*ROOM, *(f"必去：{name}" for name in targets))
            kind = "omission" if targets else "background"
            examples.append(
                Prefix(case.seed_id, kind, turn.say, INITIAL, OMITTED, expected, targets)
            )
            if targets:
                examples.extend(_variants(case.seed_id, targets[0], split))
    return tuple(examples)


@dataclass(frozen=True)
class Result:
    exact: bool
    covered: bool

    @property
    def passed(self) -> bool:
        return self.exact and self.covered


def replay(prefix: Prefix, program: VisitProgram) -> Result:
    p, current = prefix.actor, prefix.current
    alt, _ = recover(p, prefix.text, current, DAY, program)
    return score(prefix, program, alt)


def score(prefix: Prefix, program: VisitProgram, alt: ConversationRequestPatch) -> Result:
    """原补丁与事前修正共享同一授权、合并和候选可见性检查。"""
    p, current = prefix.actor, prefix.current
    hard = "hard_constraints"
    if hard in alt.explicit_fields and hard not in grounded_fields(
        alt, alt.explicit_fields, prefix.text, current, today=DAY
    ):
        return Result(False, False)
    merged = preserve_unmentioned_room_choices(
        tuple(s for s in current.hard_constraints if s not in alt.remove_hard_constraints),
        alt.set_fields.hard_constraints,
    )
    fields = alt.set_fields.model_copy(update={hard: merged})
    state = apply_request_patch(current, alt.model_copy(update={"set_fields": fields}), DAY)[0]
    exact = (
        set(state.hard_constraints) == set(prefix.expected)
        and set(alt.remove_hard_constraints) <= set(p.remove_hard_constraints)
        and set(alt.explicit_fields) - {hard} == set(p.explicit_fields) - {hard}
        and alt.clear == p.clear
        and alt.set_fields.model_dump(exclude={hard}) == p.set_fields.model_dump(exclude={hard})
    )
    if not prefix.targets:
        return Result(exact, True)
    # 对模型不利但固定的顺序。只验证唯一候选是否可见，不假定模型随后选中或交付。
    rows: list[dict[str, object]] = [{"name": name} for name in ("备选地点", *prefix.targets)]
    ranked = prioritize(rows, state.hard_constraints) if program.rank else rows
    covered = {r["name"] for r in ranked[: len(prefix.targets)]} == set(prefix.targets)
    return Result(exact, covered)
