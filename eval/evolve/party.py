"""从 61 道反思任务的字段遗漏回放中选动作。只向隔离评测交付动作名，不写运行时代码。"""

from dataclasses import dataclass
from datetime import date
from itertools import combinations, product
from typing import get_args

from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)
from backend.tools.party_clause import party_statement
from backend.tools.party_recovery import Action, Stage, recover_party
from eval.v3.phase2_split import Split, frozen_cases

# 人工复核的逐句事实。按源旅程计支持，不用 305 题调参。其余语句均应保持未知。
LABELS: dict[tuple[str, int], tuple[int, ...]] = {
    ("rf-amb-02-a", 1): (4,),
    ("rf-mid-01-c", 0): (6,),
    ("rf-mid-02-b", 6): (3,),
    ("rf-fault-01-b", 0): (6,),
    ("rf-mem-01-a", 3): (),
    ("rf-mem-01-b", 3): (),
    ("rf-mem-03-a", 3): (),
    ("rf-mem-03-b", 0): (),
    ("rf-com-02-a", 1): (4,),
    ("rf-rain-01-c", 0): (8,),
    ("rf-res-01-b", 0): (7,),
}


@dataclass(frozen=True)
class Example:
    family: str
    text: str
    expected: tuple[int, ...] | None


VALIDATION = {
    ("va-main-02-b", 1): (5,),
    ("va-amb-02-a", 1): (2,),
    ("va-fault-02-a", 0): (6,),
    ("va-mem-01-a", 3): (),
    ("va-mem-01-b", 3): (),
    ("va-mem-03-a", 3): (),
    ("va-mem-03-b", 0): (),
    ("va-adv-02-b", 0): (5,),
    ("va-rain-03-b", 0): (8,),
}


def examples(split: Split = "reflection") -> list[Example]:
    labels = LABELS if split == "reflection" else VALIDATION
    result = []
    for case in frozen_cases(split):
        for i, step in enumerate(case.user_script):
            if not step.say:
                continue
            target = labels.get((case.case_id, i))
            result.append(Example(case.seed_id or case.case_id, step.say, target))
            if target is not None:
                for value in (
                    f"如果{step.say}是否可行？",
                    f"上次的原话是“{step.say}”",
                    f"{step.say}另外带一个小朋友。",
                ):
                    result.append(Example("counterexample", value, None))
    return result


@dataclass(frozen=True)
class Score:
    stage: Stage
    actions: tuple[Action, ...]
    fixed: int
    wrong: int
    supported: bool


def measure(
    actions: tuple[Action, ...], rows: list[Example], stage: Stage, *, audience: bool = False
) -> Score:
    today = date(2026, 10, 1)
    # 相同语句同时注入初次更新与报价前最后一次补充，不能算成两个独立用户。
    contexts = (
        TravelRequest(),
        TravelRequest(
            city="大阪", rooms=1, start_date=date(2026, 12, 1), end_date=date(2026, 12, 2)
        ),
    )
    patch = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": 2}})
    fixed = wrong = 0
    families: dict[Action, set[str]] = {a: set() for a in actions}
    utterances: dict[Action, set[str]] = {a: set() for a in actions}
    for request, row in product(contexts, rows):
        text = party_statement(row.text, request, patch) if audience else row.text
        result, action = recover_party(patch, text, request, actions, today=today, stage=stage)
        if action is None:
            continue
        actual, _ = apply_request_patch(request, result, today)
        if actual.child_ages != row.expected:
            wrong += 1
        else:
            fixed += 1
            families[action].add(row.family)
            utterances[action].add(row.text)
    return Score(
        stage,
        actions,
        fixed,
        wrong,
        all(len(families[a]) >= 2 and len(utterances[a]) >= 2 for a in actions),
    )


def search(rows: list[Example], *, audience: bool = False) -> list[Score]:
    actions = get_args(Action.__value__)
    return [
        measure(options, rows, stage, audience=audience)
        for stage in get_args(Stage.__value__)
        for n in range(len(actions) + 1)
        for options in combinations(actions, n)
    ]


def select(scores: list[Score]) -> Score:
    return max(
        (s for s in scores if not s.wrong and s.supported), key=lambda s: (s.fixed, -len(s.actions))
    )


def learn() -> tuple[Action, ...]:
    best = select(search(examples()))
    if best.stage != "on_update" or not best.actions:
        raise ValueError("候选执行时机变化，需重新评审")
    validation = measure(best.actions, examples("validation"), best.stage)
    if validation.wrong or not validation.fixed:
        raise ValueError("验证分区未通过，保留原动作")
    return best.actions
