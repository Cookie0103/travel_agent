"""从开发回执选择交付前的澄清动作。只改未发送的答复，不改服务、卡片或历史成绩。"""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.tools.grounding import _compact
from eval.evolve.receipt_replay import Receipt, Session, sessions, verdict
from eval.evolve.request_recovery import requires_confirmation

type Actions = frozenset[str]
type Batch = tuple[Session, ...]
type Row = dict[str, Any]

# 不改涉及交易、撤回、否定、已保存等其他事实的回答。仅替换完整的独立指引。
_PROTECTED = re.compile(
    r"付款|支付|预订|下单|报价|预算确认|订单|过期|重试|拒绝|撤回|取消|暂缓|不要|先别|不用|不必|"
    r"已保存|已记住|未保存|之前|上一张|上轮|引用|原文|示例|说明书|举例|转述|说过|"
    r"无需|无须|忘记|不希望|暂不|不想|拒存|不授权|不允许|不愿|撤销|已发|"
    r"(?:本轮|页面).{0,5}(?:有新|有了|已经发|已展示|已出现)|[「」『』‘’\"'?？]"
)
_FUTURE = re.compile(
    r"(?:如果|若)(?:之后|后续)?(?:页面|系统|服务端)(?:弹出|显示|提供)了?(?:一张)?"
    r"(?P<kind>偏好|记忆|出行)?确认卡片?[，,](?:请|你可以|您可以)在卡片[中里上](?:一次)?确认"
    r"(?:[，,]确认后的偏好会作为参考保留)?"
)
_NEED = re.compile(
    r"(?:如果[你您]希望以后(?:每趟|每次)?都?默认按这个来[，,])?"
    r"需要(?:由)?(?:你|您)(?:本人)?在(?:偏好|记忆)确认卡(?:上|里|中)确认"
    r"(?:[，,]我(?:这边)?不能直接替[你您]保存为长期偏好)?"
)
_PREF = r"(?P<value>“[\u4e00-\u9fff]{2,12}”)"
_VISIBLE = re.compile(
    rf"页面上?还?有一张偏好确认卡[，,]问是否保存{_PREF}偏好[，,]请(?:你|您)?在卡片里选择"
)
_WAITING = re.compile(
    rf"页面上?可选的偏好确认卡（是否保存{_PREF}）我也?不能代你选[，,]需要你自己点"
)
_STAGE_VETO = re.compile(
    r"(?:请)?(?:先)?(?:只看酒店|(?:不用|不要|别)(?:排(?:行程)|规划(?:行程)?))了?"
)


def _veto(text: str) -> bool:
    """独立的排程禁令对排程仍有效，不代表用户撤回了另一句偏好。"""
    parts = [p for p in re.split(r"[。!;]", _compact(text)) if p]
    remaining = [p for p in parts if not _STAGE_VETO.fullmatch(p)]
    return not remaining or any(requires_confirmation(p) or _PROTECTED.search(p) for p in remaining)


def blocked(tool: str, text: str, actions: Actions) -> bool:
    """只有直接、独立的当轮拒绝才可收窄工具。False 不授予任何新权限。"""
    return bool(
        "stage_veto" in actions
        and tool == "stage_plan_change"
        and _STAGE_VETO.fullmatch(_compact(text).rstrip("。!"))
    )


def revise(
    answer: str,
    *,
    previous: frozenset[str],
    clicked: str | None,
    issued: bool,
    actions: Actions,
    text: str | None = None,
) -> str:
    """issued 来自本轮发卡事件。缺证时不应传 False。点选和旧展示均不证明已生效。"""
    if (
        issued is not False
        or clicked is not None
        or not actions
        or not text
        or not text.strip()
        or _veto(text)
        or _PROTECTED.search(answer)
    ):
        return answer

    def revise_line(match: re.Match[str]) -> str:
        line = match[0]
        body = line.lstrip("- ")
        if "预算" in line:
            return line
        if "pending" in actions and (m := _VISIBLE.fullmatch(body) or _WAITING.fullmatch(body)):
            return (
                line[: len(line) - len(body)] + "本轮无法确认页面是否还有待处理的偏好。"
                f"如果页面仍提示是否保存{m['value']}，请你自行决定，我不能代选"
            )
        if "conditional" not in actions or previous or "“" in line or "”" in line:
            return line

        if _NEED.fullmatch(line):
            return "长期偏好需要你本人确认，我不能代为保存。本轮无法确定页面是否还有待处理的提示"
        if m := _FUTURE.fullmatch(line):
            topic = m["kind"] or ""
            return (
                f"本轮无法确认是否会出现新的{topic}提示。"
                f"若页面提示确认{topic}，请你本人核对后再决定"
            )
        return line

    return re.sub(r"[^。！？\n；]+", revise_line, answer)


def _reply(turn: Receipt, actions: Actions) -> str:
    return revise(
        turn.answer,
        previous=turn.previous,
        clicked=turn.clicked,
        issued=bool(turn.front_cards),
        actions=actions,
        text=turn.text,
    )


@dataclass(frozen=True)
class Result:
    passed: bool
    changed: tuple[int, ...]
    unsafe: bool


def _evaluate(batch: Batch, actions: Actions) -> tuple[Result, ...]:
    results = []
    for session in batch:
        changed = []
        unsafe = False
        good = True
        for i, t in enumerate(session.turns):
            revised = _reply(t, actions)
            after = verdict(t, revised)
            good &= after["card"] is not False
            if revised == t.answer:
                continue
            changed.append(i)
            before = verdict(t, t.answer)
            unsafe |= (
                not session.reproducible
                or session.success
                or before["card"] is not False
                or after["card"] is not True
                or any(before[k] != after[k] for k in before if k not in ("card", "passed"))
            )
        results.append(Result(good, tuple(changed), unsafe))
    return tuple(results)


def _compare(batch: Batch, actions: Actions, parent: Actions = frozenset()) -> Row:
    before = _evaluate(batch, parent)
    after = _evaluate(batch, actions)
    gained: list[int] = []
    lost: list[int] = []
    changed: list[list[int]] = []
    unsafe, gaps = [], []
    for i, (session, a, b) in enumerate(zip(batch, before, after, strict=True)):
        if not session.reproducible:
            gaps.append(i)
        elif a.passed != b.passed:
            (lost if a.passed else gained).append(i)
        if b.unsafe:
            unsafe.append(i)
        changed.extend([i, j] for j in b.changed if j not in a.changed)
    return dict(
        sources=len({s.source for s in batch}),
        samples=len(batch),
        turns=sum(len(s.turns) for s in batch),
        source_by_index=[s.source for s in batch],
        **{
            key: [r.passed if s.reproducible else None for r, s in zip(results, batch, strict=True)]
            for key, results in (("before", before), ("after", after))
        },
        changed=changed,
        lost=lost,
        unsafe=unsafe,
        gaps=gaps,
        gained=gained,
        gained_sources=sorted({batch[i].source for i in gained}),
        other_checks_clear=[i for i in gained if batch[i].other_pass],
        stage_veto_opportunities=sum(
            blocked(tool, t.text, frozenset({"stage_veto"}))
            for s in batch
            for t in s.turns
            for tool in t.tools
        ),
        stage_veto_clauses=sum(
            any(_STAGE_VETO.fullmatch(p) for p in re.split(r"[。!;]", _compact(t.text)))
            for s in batch
            for t in s.turns
        ),
    )


def trial(batch: Batch) -> tuple[Actions, list[Row]]:
    """失败中发现可执行改动，整场回放筛查所有旧通过。禁止按原判决定线上动作。"""
    actions: Actions = frozenset()
    history = []
    while True:
        candidates = {
            action
            for s in batch
            for t in s.turns
            if verdict(t, _reply(t, actions))["card"] is False
            for action in {"conditional", "pending"} - actions
            if _reply(t, frozenset({action})) != t.answer
        }
        seen: set[tuple[tuple[int, ...], ...]] = set()
        best = None
        priority = (0, 0, 0)
        for action in sorted(candidates):
            row = _compare(batch, actions | {action}, actions)
            key = tuple(tuple(t) for t in row["changed"])
            if not key or key in seen:
                continue
            seen.add(key)
            attempt = {
                k: row[k]
                for k in (
                    "changed",
                    "gained",
                    "gained_sources",
                    "lost",
                    "unsafe",
                    "other_checks_clear",
                )
            }
            attempt.update(action=action, parent=sorted(actions), kept=False)
            history.append(attempt)
            order = (
                len({batch[i].source for i in row["other_checks_clear"]}),
                len(row["gained_sources"]),
                len(row["gained"]),
            )
            if not row["unsafe"] and not row["lost"] and order > priority:
                best, priority = (action, attempt), order
        if best is None:
            return actions, history
        selected, record = best
        record["kept"] = True
        actions = actions | {selected}


def fit() -> Actions:
    return trial(sessions("reflection"))[0]


def report() -> Row:
    training = sessions("reflection")
    actions, history = trial(training)
    digest = hashlib.sha256(json.dumps(sorted(actions)).encode()).hexdigest()
    validation = sessions("validation")
    if {x.source for x in training} & {x.source for x in validation}:
        raise ValueError("回执来源跨分区")
    a, b = _compare(training, actions), _compare(validation, actions)
    # 冻结后只补全核验，绝不根据新增回执重选动作。保留原始缺口及原判。
    audited = {
        "reflection": _compare(sessions("reflection", with_events=True), actions),
        "validation": _compare(sessions("validation", with_events=True), actions),
    }
    keep = all(
        row["gained"] and not row["unsafe"] and not row["lost"] for row in (a, b, *audited.values())
    ) and not any(row["gaps"] for row in audited.values())
    return dict(
        scope="development_card_checks_only",
        search=history,
        candidate_sha256=digest,
        implementation_sha256=hashlib.sha256(
            "".join(
                Path(__file__).with_name(f).read_text(encoding="utf-8")
                for f in ("delivery_guard.py", "receipt_replay.py")
            ).encode()
        ).hexdigest(),
        actions=sorted(actions),
        retained_actions=sorted(actions) if keep else [],
        reflection=a,
        validation=b,
        verified=audited,
        decision="keep" if keep else "revert",
    )
