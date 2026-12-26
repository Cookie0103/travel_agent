"""通过反思区不同任务的匿名工具顺序搜索衔接时机，不推算自动展示的任务成绩。

旧轨迹没有可验证的实时条件与卡授权，因此报告的是待审机会和原等待间隔。
最终权限、同版本和报价完整性须在实际运行时核对。
"""

import json
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from statistics import median
from typing import Literal
from uuid import UUID

from backend.domain.execution import RunContext
from backend.domain.travel_request import TravelRequest
from backend.services.views import RequestView
from backend.tools.contracts import ToolResult
from backend.tools.hotel_followup import Program, plan
from eval.v3.cases import ROOT


@dataclass(frozen=True)
class Decision:
    first: bool
    next_step: Literal["show", "empty_panel", "other"]
    gap_ms: int | None = None


def retired(
    batch: Literal["p335-paired/current", "p337-paired/off", "p337-paired/on"],
) -> list[Decision]:
    if batch not in {"p335-paired/current", "p337-paired/off", "p337-paired/on"}:
        raise ValueError("仅允许已退役的本地运行")
    folder = ROOT / ".cache" / batch / "traces"
    decisions = [row for path in sorted(folder.rglob("*.jsonl")) for row in _read(path)]
    if not decisions:
        raise ValueError("没有可供验证的酒店工具轨迹")
    return decisions


def _read(path: Path) -> list[Decision]:
    spans = [json.loads(line) for line in path.read_bytes().splitlines()]
    tools = sorted(
        (s for s in spans if s["name"].startswith("tool.")), key=lambda s: s["start_time"]
    )
    out = []
    for i, span in enumerate(tools):
        a = span["attributes"]
        if (
            span["name"] != "tool.search_hotel_offers"
            or a["tool.status"] != "ok"
            or a["tool.result_empty"]
            or a["tool.argument_keys"] != ["expected_revision"]
            or not a.get("travel.evidence_ids")
        ):
            continue
        following = tools[i + 1] if i + 1 < len(tools) else None
        b = following["attributes"] if following else {}
        if (
            not following
            or following["name"] != "tool.present_travel_result"
            or b["tool.status"] != "ok"
            or sorted(b["tool.argument_keys"]) != ["component", "expected_revision"]
            or not set(b.get("travel.evidence_ids", ())) <= set(a["travel.evidence_ids"])
        ):
            out.append(Decision(i == 0, "other"))
        elif b["tool.result_empty"] or not b.get("travel.evidence_ids"):
            out.append(Decision(i == 0, "empty_panel"))
        else:
            gap = datetime.fromisoformat(following["start_time"]) - datetime.fromisoformat(
                span["end_time"]
            )
            if gap.total_seconds() < 0:
                raise ValueError("酒店查询与展示重叠，无法确定先后")
            out.append(Decision(i == 0, "show", round(gap.total_seconds() * 1000)))
    return out


@dataclass(frozen=True)
class Score:
    matching_panels: int
    empty_panels: int
    diverging_steps: int
    historical_gap_ms_p50: float | None


def score(rows: list[Decision], program: Program) -> Score:
    selected = [
        r for r in rows if program.policy == "full" or (program.policy == "first" and r.first)
    ]
    gaps = [r.gap_ms for r in selected if r.next_step == "show" and r.gap_ms is not None]
    return Score(
        len(gaps),
        sum(r.next_step == "empty_panel" for r in selected),
        sum(r.next_step == "other" for r in selected),
        median(gaps) if gaps else None,
    )


ARCHIVE = ROOT / "docs/phase2/evidence/monthly/hotel_reflection.json"
LOCK = "06227a7af436e451a7ce584b0176d7b19ed426179abc0496d66aad07fdfd429e"
POLICIES = (Program("manual"), Program("first"), Program("full"))


def aggregate() -> bytes:
    """只用 201 反思区两次预检，按不同旅程统计适用位置。"""
    root = ROOT / ".cache/p337-dev-live"
    records = [json.loads(line) for line in (root / "trials.jsonl").read_bytes().splitlines()]
    if len(records) != 2 or {r["case_id"] for r in records} != {"rf-main-03-b", "rf-mid-01-c"}:
        raise ValueError("反思来源不符")
    by_case: dict[str, list[Decision]] = {r["trace_id"]: [] for r in records}
    for path in sorted((root / "traces").rglob("*.jsonl")):
        with path.open(encoding="utf-8") as stream:
            trace = json.loads(next(stream))["context"]["trace_id"].removeprefix("0x")
        by_case[trace].extend(_read(path))
    if len(by_case) != 2 or not all(by_case.values()):
        raise ValueError("反思轨迹不完整")
    summaries = [{p.policy: asdict(score(rows, p)) for p in POLICIES} for rows in by_case.values()]
    return (json.dumps(dict(scope="reflection_only", journeys=summaries), indent=2) + "\n").encode()


def audit_retired() -> bytes:
    """只读退役试次。分桶后舍弃单次记录、身份标识和原始时间。"""

    def summarize(rows: list[Decision]) -> dict[str, object]:
        return {p.policy: asdict(score(rows, p)) for p in POLICIES}

    study = dict(
        scope="historical_actions_only",
        audit_p335_current=summarize(retired("p335-paired/current")),
        audit_p337_on=summarize(retired("p337-paired/on")),
        audit_p337_off=summarize(retired("p337-paired/off")),
        release_authorized=False,
    )
    return (json.dumps(study, indent=2) + "\n").encode()


def frozen() -> bytes:
    payload = ARCHIVE.read_bytes().replace(b"\r\n", b"\n")
    if sha256(payload).hexdigest() != LOCK:
        raise ValueError("反思酒店动作聚合记录已变化")
    return payload


def learn(rows: list[Decision] | None = None) -> Program:
    # 单次发现下一步冲突或报价为空就拒绝该范围，同分优先更保守的时机。
    if rows is None:
        groups = json.loads(frozen())["journeys"]
        return replicated([{p: Score(**g[p.policy]) for p in POLICIES} for g in groups])
    else:
        scores = {p: score(rows, p) for p in POLICIES}
    eligible = [p for p, s in scores.items() if not s.diverging_steps and not s.empty_panels]
    return max(eligible, key=lambda p: scores[p].matching_panels)


def replicated(groups: list[dict[Program, Score]]) -> Program:
    """只接受每个触发位置均有至少两个独立旅程支持的规则，整段优先级由覆盖量决定。"""
    winners = []
    manual, first, full = POLICIES
    for program in POLICIES:
        if any(g[program].diverging_steps or g[program].empty_panels for g in groups):
            continue
        if program != manual and sum(g[first].matching_panels > 0 for g in groups) < 2:
            continue
        if (
            program == full
            and sum(g[full].matching_panels > g[first].matching_panels for g in groups) < 2
        ):
            continue
        winners.append(program)
    return max(winners, key=lambda p: sum(g[p].matching_panels for g in groups))


def challenge(policy: Program) -> dict[str, int]:
    """只改变一个触发条件。未提交的表单、用户取消、预算待选等不能自动衔接。"""
    context = RunContext(UUID(int=1))
    request = TravelRequest(
        revision=7,
        city="札幌",
        start_date=date(2027, 2, 1),
        end_date=date(2027, 2, 4),
        adults=2,
        rooms=1,
        child_ages=(),
    )
    dialogue: dict[str, object] = dict(
        goal_prompt="帮我比较札幌的酒店",
        goal_prompt_truncated=False,
        pending_tasks=["hotel_comparison"],
        ready_tasks=["hotel_comparison"],
        missing_fields=[],
        awaiting_field=None,
    )
    state: dict[str, object] = dict(
        request=RequestView.from_request(request).model_dump(mode="json"),
        conversation=dialogue,
        bookings=[],
        bookings_truncated=False,
        saved_plan=None,
        pending_draft=None,
        awaiting_hotel_selection=False,
        requires_hotel_selection=False,
    )
    quote = dict(
        offer_id=str(UUID(int=2)),
        evidence_id=str(UUID(int=3)),
        currency="JPY",
        total="38000",
        room_type="双床房",
        hotel_name="测试夹具",
        hotel_id="demo",
    )
    ok = ToolResult(
        {
            "offers": [quote],
            "choice_card": "none",
            "relaxation": {"cause": "budget", "in_budget": 1},
        },
        evidence_ids=(quote["evidence_id"],),
    )
    args: dict[str, object] = {"expected_revision": 7}

    def triggers(
        a: dict[str, object] = args,
        r: ToolResult = ok,
        s: dict[str, object] = state,
        *,
        confirmed: bool = True,
        first: bool = True,
    ) -> bool:
        return plan(policy, context, a, r, s, confirmed=confirmed, first=first) is not None

    protected = [
        triggers(confirmed=False),
        triggers(s=state | {"awaiting_travel_details": True}),
        triggers(s=state | {"conversation": dialogue | {"goal_prompt": "不要查酒店"}}),
        triggers(s=state | {"conversation": dialogue | {"missing_fields": ["child_ages"]}}),
        triggers(s=state | {"selected_hotel_stays": [{}]}),
        triggers({"expected_revision": 6}),
        triggers(args | {"preview_night": "2027-02-01"}),
        triggers(args | {"segment_arrive": "2027-02-01"}),
        triggers(args | {"hotel_id": "demo"}),
        triggers(args | {"limit": 1}),
        triggers(r=replace(ok, empty=True)),
        triggers(r=replace(ok, code="timeout")),
        triggers(r=replace(ok, data=ok.data | {"choice_card": "shown"})),
        triggers(r=replace(ok, data=ok.data | {"offers": [quote | {"total": None}]})),
    ]
    return dict(
        eligible_triggered=int(triggers()),
        protected=len(protected),
        false_triggers=sum(protected),
        after_other_tool=int(triggers(first=False)),
    )


def experiment() -> dict[str, object]:
    if aggregate() != frozen():
        raise ValueError("本地退役轨迹与聚合凭据不符")
    policy = learn()
    audit = audit_retired()
    if audit != ARCHIVE.with_name("hotel_followup.json").read_bytes().replace(b"\r\n", b"\n"):
        raise ValueError("外部退役轨迹审计不符")
    return dict(
        audit=json.loads(audit),
        candidate=asdict(policy),
        synthetic_conditions={p.policy: challenge(p) for p in POLICIES},
        **json.loads(frozen()),
    )


if __name__ == "__main__":
    print(json.dumps(experiment(), indent=2))
