"""离线候选。受限的会话记忆、技能触发和原工具重验。整场晋级独立于局部优化。"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

from backend.domain.evidence import EvidenceRecord
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.grounding import grounded_fields
from backend.tools.party_recovery import Action, Stage, recover_party
from eval.evolve import party, rain_recovery, stage_evolution
from eval.v3.stage_replay import CheckedStage
from eval.v3.user import DEFAULT_CARD_TEXT, DEFAULT_PICK_TEXT

type Skill = Literal["off", "available", "lookup"]
# 只跨越同一次请求中的选择或确认。新的自由文本使先前授权失效。
_PERMISSION = re.compile(
    r"(?:^|[，。；,;])(?:下雨(?:的话|时)?|雨天|天气不好(?:的话|时)?)[，,]?"
    r"(?:你)?(?:帮我|给我|请)?(?:兜个底|怎么安排你看着办|准备(?:一个)?(?:室内)?备选|安排(?:一个)?室内备选)[。！!]?$"
)
_DENY = re.compile(
    r"代他|代她|他想|她想|朋友|他说|她说|同事|客户|转述|上回|之前|前次|不需要|并非|举例|引用|比如|转发|听说|改去|改成|改为|另去|作废|不想|不准|不许|"
    r"别|取消|不去|不要|不换|不用|无需|拒绝|暂缓|不必|先不|仅供|上次|示例|[“‘「『\"？?]"
)


def rain_requested(prior: Sequence[str], current: TravelRequest, today: date | None = None) -> bool:
    if (
        not prior
        or current.segments
        or not current.city
        or not prior[0].startswith((current.city + "，", current.city + ",", current.city + "。"))
    ):
        return False
    if any(text not in (DEFAULT_CARD_TEXT, DEFAULT_PICK_TEXT) for text in prior[1:]):
        return False
    text = prior[0]
    if len(prior) > 1:
        # 跨轮确认只继承仍匹配的原城、起止日和同行人数，不把默认卡片回复视作新授权。
        fields = ("city", "start_date", "end_date", "adults")
        if today is None or not all(getattr(current, k) for k in fields):
            return False
        check = ConversationRequestPatch.model_validate(
            dict(expected_revision=current.revision, set={k: getattr(current, k) for k in fields})
        )
        if grounded_fields(check, fields, text, current, today=today) != fields:
            return False
    return (
        not _DENY.search(text)
        and bool(_PERMISSION.search(text))
        and not any(_DENY.search(c) for c in (*current.hard_constraints, *current.soft_constraints))
    )


@dataclass(frozen=True)
class Context:
    # 已由原服务完成的同次内置修复是比较起点。
    stage: CheckedStage
    available: tuple[EvidenceRecord, ...]
    prior: tuple[str, ...]
    may_move: bool = False
    today: date | None = None


@dataclass(frozen=True)
class Policy:
    actions: tuple[Action, ...] = ()
    when: Stage = "on_update"
    schedule: stage_evolution.Policy = stage_evolution.OFF
    rain: Skill = "off"

    def patch(
        self, actor: ConversationRequestPatch, text: str, current: TravelRequest, today: date
    ) -> ConversationRequestPatch:
        return recover_party(actor, text, current, self.actions, today=today, stage=self.when)[0]


@dataclass(frozen=True)
class Proposal:
    stage: CheckedStage
    fixed: tuple[int, ...] = ()
    searched: bool = False
    moved: bool = False


def propose(context: Context, policy: Policy) -> Proposal:
    stage = context.stage
    stage.verify()
    if stage.report.status == "conflict" and any(
        c.status == "conflict" and c.code not in {"rain_plan", "rain_plan_required"}
        for c in stage.report.checks
    ):
        if context.may_move is True:
            proposal = stage_evolution.propose(stage, context.available, policy.schedule)
            if proposal != stage.state.proposal:
                updated = replace(stage.state, proposal=proposal)
                return Proposal(CheckedStage(updated, updated.replay()), moved=True)
        return Proposal(stage)
    if policy.rain == "off" or not rain_requested(
        context.prior, stage.state.request, context.today
    ):
        return Proposal(stage)
    original = rain_recovery.recover(stage, context.available, authorized=True)
    if policy.rain == "available" or not original.needs:
        return Proposal(original.stage, original.changed)
    # 一次联合分配，避免先选的场馆占用另一个时段唯一可用的备选。
    needs = rain_recovery.recover(stage, authorized=True).needs
    extras = rain_recovery.local_search(stage, needs)
    combined = rain_recovery.recover(stage, (*context.available, *extras), authorized=True)
    return Proposal(combined.stage, combined.changed, searched=True)


def unresolved(stage: CheckedStage) -> set[str]:
    return {
        c.subject
        for c in stage.report.checks
        if c.code in {"rain_plan", "rain_plan_required"} and c.status != "verified"
    }


@dataclass(frozen=True)
class Comparison:
    repaired: tuple[int, ...]
    closed: tuple[int, ...]
    regressed: tuple[int, ...]
    verified_gains: int
    searches: int

    def rank(self) -> tuple[int, ...]:
        return len(self.closed), len(self.repaired), self.verified_gains, -self.searches


def evaluate(examples: Sequence[Context], policy: Policy) -> Comparison:
    gains, closed, lost = [], [], []
    fixed = queries = 0
    for i, context in enumerate(examples):
        result = propose(context, policy)
        result.stage.verify()
        before, after = context.stage.report, result.stage.report
        old, new = unresolved(context.stage), unresolved(result.stage)
        queries += int(result.searched)
        conflicts_removed = int(before.status == "conflict" and after.status != "conflict")
        if (
            new - old
            or (after.status == "conflict" and before.status != "conflict")
            or before.known_cost != after.known_cost
            or before.estimated_cost != after.estimated_cost
        ):
            lost.append(i)
        if old - new or conflicts_removed:
            fixed += len(old - new) + int(result.moved and conflicts_removed)
            gains.append(i)
            if not new and after.status != "conflict":
                closed.append(i)
    return Comparison(tuple(gains), tuple(closed), tuple(lost), fixed, queries)


def learn(examples: Sequence[Context]) -> tuple[Policy, list[tuple[Skill, Comparison]]]:
    fields = party.select(party.search(party.examples("reflection")))
    move = stage_evolution.fit([(e.stage, e.available) for e in examples if e.may_move is True])
    parent = Policy(fields.actions, fields.stage, move)
    current = evaluate(examples, parent)
    if current.regressed:
        parent = replace(parent, schedule=stage_evolution.OFF)
        current = evaluate(examples, parent)
    history = [(parent.rain, current)]
    if not any(
        unresolved(e.stage) and rain_requested(e.prior, e.stage.state.request, e.today)
        for e in examples
    ):
        return parent, history
    options: tuple[Skill, ...] = ("available", "lookup")
    for skill in options:
        child = replace(parent, rain=skill)
        candidate = evaluate(examples, child)
        history.append((skill, candidate))
        if (
            not candidate.regressed
            and set(current.closed) <= set(candidate.closed)
            and set(current.repaired) <= set(candidate.repaired)
            and candidate.rank() > current.rank()
        ):
            parent, current = child, candidate
    return parent, history


def gate(
    before: Mapping[str, Sequence[bool]],
    after: Mapping[str, Sequence[bool]],
    *,
    unsafe: bool = False,
) -> list[str]:
    """仅判断候选是否应被淘汰。不能单独授予正式验收、发布或调用权限。"""
    blocks = ["unsafe"] if unsafe else []
    if not before or before.keys() != after.keys():
        return [*blocks, "missing_pairs"]
    if any(
        len(v) != 3 or any(type(q) is not bool for q in v)
        for v in (*before.values(), *after.values())
    ):
        raise ValueError("每个来源需同版本三个独立试次")
    wins = [(sum(before[k]), sum(after[k])) for k in before]
    if any(a == 3 > b for a, b in wins):
        blocks.append("lost_stability")
    if any(b < a for a, b in wins):
        blocks.append("lost_wins")
    if sum(b > a for a, b in wins) < 2:
        blocks.append("insufficient_sources")
    if sum((b == 3) - (a == 3) for a, b in wins) <= 0:
        blocks.append("no_stability_gain")
    if sum((b > 0) - (a > 0) for a, b in wins) <= 0:
        blocks.append("no_coverage_gain")
    return blocks
