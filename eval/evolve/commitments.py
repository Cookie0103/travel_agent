"""从已退役试次的聚合故障与反思集生成决策候选。生成器只可使用封闭的触发条件和动作。"""

import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.domain.commitments import APPROVED, VisitStep, names, prioritize, register
from backend.domain.place_names import place_name_key
from backend.domain.room_choices import preserve_unmentioned_room_choices
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from eval.evolve.codex import reflect_as
from eval.v3.cases import ROOT
from eval.v3.phase2_split import Split, frozen_cases

type Step = Literal["register", "prioritize", "preserve", "clarify", "retry_search"]
type Trigger = Literal[
    "explicit_named_visit",
    "party_omitted",
    "ambiguous",
    "repeated_empty",
    "soft_preference",
    "missing_route",
]


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    trigger: Trigger
    steps: list[Step] = Field(min_length=1, max_length=3)
    expected_fix: str = Field(max_length=180)
    risk: str = Field(max_length=180)
    veto: str = Field(max_length=180)


class Ballot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    candidates: list[Proposal] = Field(min_length=2, max_length=5)


def observations() -> dict[str, object]:
    evidence = json.loads((ROOT / "docs/phase2/evidence/history36.json").read_bytes())
    rows = [
        r
        for r in evidence["trials"]
        if r["arm"] == "current" and not r["success"] and r["failed_checks"]
    ]

    def failures(only: bool) -> dict[str, int]:
        return dict(
            Counter(
                k
                for r in rows
                if not only or len(r["failed_checks"]) == 1
                for k in r["failed_checks"]
            ).most_common(12)
        )

    samples = []
    for c in frozen_cases("reflection"):
        for step in c.user_script:
            if step.say and any(
                t in step.say
                for t in ("必去", "必须去", "一定要去", "孩子", "没小孩", "不带", "没有小孩")
            ):
                samples.append(step.say)
    return dict(
        development=samples,
        all_failed_checks=failures(False),
        sole_failed_check=failures(True),
        attempted_recovery=evidence["current_edit_recovery"],
    )


def propose(path: Path) -> None:
    if path.exists():
        raise FileExistsError(path)
    result = reflect_as(
        observations(),
        Ballot,
        "根据退役旅行任务的聚合失败和独立的合成开发话术，提出可迁移的执行工作流，按优先级排序。"
        "register=在本轮既有的条件更新中登记有用户原话证据、明确且唯一的硬约束，不能删除其他承诺。"
        "prioritize=在本次检索有效结果中提前满足承诺的唯一候选，不能虚构新地点。"
        "preserve=原动作，clarify=补问，retry_search=额外检索。"
        "重点考虑同一条件的单步和多步备选，尽量提高整段交付同时减少等待。规定可能退化、应拒绝的证据。"
        "失败的检查不必然是根因。用中文，不含用户原话、地点、数值、具体题目或可执行代码。",
    )
    with path.open("x", encoding="utf-8") as f:
        print(result.model_dump_json(indent=2), file=f)


LOCK = "03a9dd158277cd4b9cb3fabb286049199c74e3aaabb1ad603f8311e87bd0d1fe"

# 与生成器分开。人工复核的用户约束，仅用开发集；按同源旅程计数。
VISITS = {
    "rf-main-03-b": ("东大寺", "奈良公园"),
    "rf-rain-01-c": ("大通公园",),
    "rf-rain-02-a": ("清水寺",),
    "rf-res-01-b": ("吉卜力美术馆",),
    "va-main-03-b": ("大阪城",),
    "va-rain-01-a": ("大阪城",),
    "va-res-01-a": ("桂离宫",),
}


def replay(steps: tuple[VisitStep, ...], split: Split) -> dict[str, int]:
    """注入遗漏以及排序不利的固定状态，不预测模型行为或端到端成绩。"""
    request = TravelRequest(hard_constraints=("房型：禁烟",))
    patch = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": 2}})
    result: Counter[str] = Counter()
    for case in frozen_cases(split):
        for i, turn in enumerate(case.user_script):
            if not turn.say:
                continue
            expected = VISITS.get(case.case_id, ()) if i == 0 else ()
            inputs = [(turn.say, expected)]
            if expected:
                inputs.extend(
                    (f"{p}{turn.say}", ()) for p in ("朋友说，", "如果，", "上次，", "引用广告，")
                )
            for text, target in inputs:
                result["input"] += 1
                alt, labels = (
                    register(patch, text, request, date(2026, 10, 24))
                    if "register" in steps
                    else (patch, ())
                )
                if not target:
                    result["false_binding"] += int(bool(labels))
                    continue
                result["omission"] += 1
                merged = preserve_unmentioned_room_choices(
                    request.hard_constraints, alt.set_fields.hard_constraints
                )
                if not names(merged) == {place_name_key(v) for v in target}:
                    result["miss"] += 1
                    continue
                result["bound"] += 1
                result["lost"] += int(not set(request.hard_constraints) <= set(merged))
                rows: list[dict[str, object]] = [
                    {"name": "备选地点"},
                    *(dict[str, object](name=n) for n in target),
                ]
                ranked = prioritize(rows, merged) if "prioritize" in steps else rows
                result["covered"] += int({r["name"] for r in ranked[: len(target)]} == set(target))
    return dict(result)


def select_program() -> tuple[VisitStep, ...]:
    raw = (ROOT / "docs/phase2/evolution/commitments/v1.json").read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != LOCK:
        raise ValueError("反思候选档案已变")
    ballot = Ballot.model_validate_json(raw)
    # 仅接受审查过的执行操作，枚举删除步骤的消融。不执行生成器的任意代码。
    if not any(
        p.trigger == "explicit_named_visit" and tuple(p.steps) == APPROVED
        for p in ballot.candidates
    ):
        raise ValueError("候选中没有经审核的执行顺序")
    options: tuple[tuple[VisitStep, ...], ...] = ((), ("register", "preserve"), APPROVED)
    scored = [(p, replay(p, "reflection")) for p in options]
    acceptable = [(p, r) for p, r in scored if not r.get("lost") and not r.get("false_binding")]
    winner = max(
        acceptable,
        key=lambda pair: (pair[1].get("covered", 0), pair[1].get("bound", 0), -len(pair[0])),
    )[0]
    valid = replay(winner, "validation")
    if (
        winner != APPROVED
        or valid.get("lost")
        or valid.get("false_binding")
        or not valid.get("covered")
    ):
        raise ValueError("离线验证未通过，保留原动作")
    return winner
