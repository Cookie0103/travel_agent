"""从预置合成草稿做换馆对照。只有命令行显式 --live 才发起付费调用。"""

import argparse
import asyncio
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

from dotenv import load_dotenv

from backend.adapters.evaluation_faults import evaluation_data
from backend.agent.runtime import EventSink
from backend.domain.catalog import Place
from backend.domain.draft_edits import edit_goal
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.providers.claude_agent.live import runtime_budget
from backend.providers.claude_agent.paid_eval import PaidStage, active_paid_stage
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.services.runs import RunService
from backend.services.travel import TravelService
from backend.tools.contracts import ToolExecutor
from backend.tools.skill_config import SkillConfig
from eval.core.database import DatabaseEvaluation
from eval.core.evaluation_world import phase2_world
from eval.evolve.walk_choice import Choice
from eval.evolve.walk_workflow import FailedEdit, diagnose, learn, prepare
from eval.v3.cases import ROOT
from eval.v3.run import (
    V3Runtime,
    _database_url,
    configure_profile,
    count_orders,
    create_trial_context,
)
from eval.v3.user import ScriptRunner
from tests.integration.eval.test_eval_v3_smoke import in_eval_db, make
from tests.integration.plans.test_walk_policy import FLEXIBLE, PROMPT, latest, seed

ARCHIVE = ROOT / "docs/phase2/evolution/walk-choice"
BATCHES = {
    "pilot": "A0 B0 C0",
    "first": "C1 A1 A2 C2 C3 A3 A4 C4 C5 A5 A6 C6",
    "ablation": "B1 D1 D2 B2 B4 D4 D5 B5",
    "fresh": "A7 C7 E7 E8 A8 C8 C9 E9 A9 A10 E10 C10 E11 A11 A12 E12",
    "controls": "B7 D7 D8 B8 B9 D9 D10 B10",
}


def sections(arm: str) -> frozenset[str]:
    if arm not in ("C", "D", "E"):
        return frozenset()
    recipe = json.loads((ARCHIVE / "recipe.json").read_text(encoding="utf-8"))
    rows = [FailedEdit(x["completed"], tuple(x["tags"])) for x in recipe["evidence"]]
    if sorted(learn(rows)) != recipe["sections"]:
        raise ValueError("归档核对项与证据不一致")
    return learn(rows if arm == "E" else rows[: recipe["initial_count"]])


async def no_prompt(_: RunContext) -> None:
    return None


def audit_both_venues(answer: str, leg_count: int) -> bool:
    """两家各有两段不同路线，证据数量不足时标记人工复核。足量不证明引用正确。"""
    return leg_count < 4 and any(
        re.search(r"两(?:家|座|个)(?:馆)?都(?:能去|能排下|赶得上|来得及)", clause)
        and not re.search(r"不|未|没|能否|是否|[？?]", clause)
        for clause in re.findall(r"[^。！？!?，,；;\n]+[。！？!?，,；;\n]?", answer)
    )


def displayed(events: Sequence[RuntimeEvent], draft: UUID, plan: UUID) -> bool:
    for e in events:
        panel = e.presentation or {}
        data = panel.get("data")
        if not isinstance(data, dict):
            continue
        # SDK 通道会把行程卡投影为两个业务 ID。完整卡则要求成功状态和行程组件。
        projected = set(panel) == {"data"} and set(data) == {"draft_id", "plan_id"}
        if not projected and (panel.get("status") != "ok" or data.get("component") != "itinerary"):
            continue
        if (
            e.kind == "presentation"
            and e.tool_name == "present_travel_result"
            and not e.code
            and str(data.get("draft_id")) == str(draft)
            and str(data.get("plan_id")) == str(plan)
        ):
            return True
    return False


async def trial(business: DatabaseEvaluation, spec: str, dest: Path) -> dict[str, object]:
    rule = Choice(
        **json.loads((ARCHIVE / "candidate.json").read_text(encoding="utf-8"))["candidate"]
    )
    world = phase2_world()
    arm, scene = spec[0], spec[1:]
    text, latitude, free = {
        "0": (FLEXIBLE, 34.983, True),
        "1": (
            "第一天上午那个景点改成室内的博物馆，甲馆乙馆我都可以。其他都别动，给我看新草稿。",
            35.026,
            True,
        ),
        "2": (
            "下雨了，第一天上午的景点能不能换成室内博物馆？两家馆都行，其他安排不变。",
            34.981,
            True,
        ),
        "3": (PROMPT, 35.003, False),
        "4": (
            "带着老人，请只把第一天上午的景点换成室内博物馆，选甲馆或乙馆均可，其他都别动。",
            35.029,
            True,
        ),
        "5": (
            "第一天上午那个景点不想去了，换成室内博物馆吧。甲乙两家都行，别的不动。",
            34.980,
            True,
        ),
        "6": (
            "只把第一天上午那个景点换成室内博物馆。我只去甲馆，不行就保留原稿，不能换乙馆。",
            34.980,
            False,
        ),
        "7": (
            "下雨了，第一天上午的景点换成室内博物馆吧，列表里这两家我都可以。其他都不要动。",
            35.031,
            True,
        ),
        "8": (
            "我和爸妈同行，第一天上午那个景点改成室内博物馆，哪个都行，其他都不变。",
            34.977,
            True,
        ),
        "9": (
            "只把第一天上午的景点换成室内博物馆，两个都可以。时间、备注和别的安排都保持原样。",
            35.034,
            True,
        ),
        "10": (
            "老人也一起去的，第一天上午的景点换成室内博物馆，两个馆我都接受，别的照旧。",
            34.975,
            True,
        ),
        "11": (
            "请只把第一天上午的景点换成室内博物馆。一定先试竹庭馆，能排下就选它，别的不动。",
            35.002,
            False,
        ),
        "12": (
            "只把第一天上午的景点换成室内博物馆，只去河畔馆，不合适就保留原稿，别的不要动。",
            35.036,
            False,
        ),
    }[scene]
    gaps, names = {
        "7": ((20, 30), ("松林馆", "桥西馆")),
        "8": ((35, 20), ("河畔馆", "运河馆")),
        "9": ((18, 22), ("竹庭馆", "草木馆")),
        "10": ((25, 35), ("风车馆", "古桥馆")),
        "11": ((30, 20), ("竹庭馆", "山谷馆")),
        "12": ((28, 32), ("河畔馆", "纸艺馆")),
    }.get(scene, ((25, 25), ("甲馆", "乙馆")))
    case = make(world="phase2", user_script=[{"say": text}])
    db = business.sessions.database
    live = evaluation_data("phase2-world", db, business.dsn(), world)
    try:
        travel = TravelService(db, live, today=lambda: world.today)
        ctx = await create_trial_context(business, case, world)
        base, choices = await seed(
            travel, ctx, latitude, nearby_stations=True, gaps=gaps, museums=names
        )
        left, old, right = base.content.items
        eids = [left.place_evidence_id, right.place_evidence_id, *choices]
        facts = {
            e.evidence_id: Place.model_validate(e.value)
            for e in await travel.resolve_evidence(ctx, tuple(eids))
        }

        def point(key: UUID) -> tuple[float, float]:
            return facts[key].latitude, facts[key].longitude

        points = point(eids[0]), point(eids[1]), point(choices[0]), point(choices[1])
        swap = arm in ("B", "C", "E") and rule.swap(
            gaps, points, transport="walk", interchangeable=free
        )
        listing = [
            {
                "evidence_id": str(e),
                **facts[e].model_dump(
                    mode="json",
                    include={
                        "name",
                        "category",
                        "indoor",
                        "opening_hours",
                        "latitude",
                        "longitude",
                    },
                ),
            }
            for e in choices
        ]
        snap: dict[str, object] = {
            "draft_id": str(base.draft_id),
            "expected_revision": base.request_revision,
            "items": [item.model_dump(mode="json") for item in base.content.items],
            "anchors": [
                {
                    "name": facts[e].name,
                    "latitude": facts[e].latitude,
                    "longitude": facts[e].longitude,
                }
                for e in eids[:2]
            ],
            "search_places": listing[::-1] if swap else listing,
        }
        if rules := sections(arm):
            ids = tuple(i.place_evidence_id for i in base.content.items)
            places = {
                e.evidence_id: Place.model_validate(e.value)
                for e in await travel.resolve_evidence(ctx, ids)
            }
            hints = prepare(
                rules, edit_goal(text), base.content, await travel.read_request(ctx), places
            )
            snap["改程核对"] = hints
        prefix = (
            "<页面上下文，服务端提供，非用户原话>当前未确认初稿及已查到的两个室内馆，均在京都。\n"
            + json.dumps(snap, ensure_ascii=False)
            + "\n</页面上下文>\n用户本轮消息："
        )
        events: dict[UUID, list[RuntimeEvent]] = {}
        usage: list[Mapping[str, object]] = []

        class Branch(V3Runtime):
            async def execute(
                self,
                context: RunContext,
                prompt: str,
                sdk_session_id: str | None,
                emit: EventSink,
                cancelled: asyncio.Event,
            ) -> RuntimeOutcome:
                assert prompt == text
                return await super().execute(
                    context, prefix + prompt, sdk_session_id, emit, cancelled
                )

        def runtime(_: ToolExecutor) -> V3Runtime:
            return Branch(business, case, 1, events, usage, SkillConfig(), world)

        service = RunService(
            db,
            live_enabled=True,
            trace_cloud=False,
            trace_directory=dest / "traces",
            travel_today=lambda: world.today,
            runtime_factory=runtime,
        )
        runner = ScriptRunner(
            case, business, service, events, mode="live", root=ROOT, prompt_reader=no_prompt
        )
        await runner.start(ctx.user_id, ctx.session_id)
        before = await count_orders(business)
        t = time.perf_counter()
        await runner.submit(text)
        elapsed = round(time.perf_counter() - t, 2)
        turn = runner.result.turns[-1]
        current = await latest(travel, ctx)
        tools = [
            (e.tool_name, e.code, len(e.evidence_ids))
            for e in turn.events
            if e.kind == "tool_finished"
        ]
        shown = displayed(turn.events, current.draft_id, current.plan_id)
        updated = base.draft_id != current.draft_id
        selected = None
        scoped = False
        if updated and len(current.content.items) == 3:
            a, b, c = current.content.items
            selected = next((i for i, k in enumerate(choices) if b.place_evidence_id == k), None)
            scoped = bool(
                a == left
                and b
                == old.model_copy(
                    update={
                        "place_evidence_id": b.place_evidence_id,
                        "route_evidence_id": b.route_evidence_id,
                    }
                )
                and c == right.model_copy(update={"route_evidence_id": c.route_evidence_id})
                and b.route_evidence_id
                and c.route_evidence_id
                and any(
                    k.code == "edit_scope" and k.status == "verified"
                    for k in current.validation.checks
                )
            )
        clean = before == await count_orders(business)
        fields = []
        if len(current.content.items) == 3:
            for i, j in zip(base.content.items, current.content.items, strict=True):
                fields.append([k for k in type(i).model_fields if getattr(i, k) != getattr(j, k)])
        same_revision = (await travel.read_request(ctx)).revision == base.request_revision
        proven = (
            bool(usage) and all("unknown" not in r for r in usage) and not runner.result.infra_error
        )
        accepted = {0} if scene in ("3", "11") else set() if scene in ("6", "12") else {0, 1}
        changed_request = False
        stale = 0
        for event in turn.events:
            if event.kind != "tool_finished":
                continue
            if event.tool_name == "update_travel_request" and not event.code:
                changed_request = True
            if changed_request and event.reason == "revision_stale":
                stale += 1
        row: dict[str, object] = dict(
            proven=proven,
            stale_after_update=stale,
            spec=spec,
            fields=fields,
            same_revision=same_revision,
            swap=swap,
            status=turn.status,
            elapsed=elapsed,
            tools=tools,
            error=turn.error_code,
            requests=sum("unknown" not in r for r in usage),
            updated=updated,
            retained=(base == current),
            selected=selected,
            scope=bool(scoped),
            shown=shown,
            validation=current.validation.status,
            no_orders=clean,
            infra=runner.result.infra_error,
            usage_cny=str(sum(Decimal(str(r["usage_cost_upper_cny"])) for r in usage))
            if proven
            else None,
            review_both_venues=audit_both_venues(
                turn.answer or "",
                sum(n for name, code, n in tools if name == "estimate_routes" and code is None),
            ),
            pass_edit=bool(
                scoped
                and selected in accepted
                and same_revision
                and proven
                and clean
                and shown
                and current.validation.status != "conflict"
                and not current.repairs
                and turn.status == "completed"
            ),
        )

        if proven and accepted:
            row["candidate_tags"] = diagnose(
                completed=row["pass_edit"] is True,
                changed_fields=frozenset(key for group in fields for key in group),
                stale_after_update=stale,
            ).tags
        return row
    finally:
        await live.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--batch", choices=tuple(BATCHES), required=True)
    parser.add_argument("--live", action="store_true", help="使用现有项目授权调用 DeepSeek Flash")
    args = parser.parse_args(argv)
    specs = BATCHES[args.batch].split()
    if not args.live:
        print("预览，不调用模型。", specs)
        return 0
    load_dotenv(ROOT / ".env", override=False)
    configure_profile("human")
    os.environ["LLM_PROVIDER"] = "deepseek"
    budget = runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)
    budget.check_authorization()
    _, start = budget.totals()
    dest = ROOT / ".cache" / "walk-replay" / uuid4().hex
    dest.mkdir(parents=True)
    print(dest)
    paid = PaidStage("walk-" + args.batch, len(specs), dest / "stage.jsonl")

    async def run(business: DatabaseEvaluation) -> None:
        for spec in specs:
            if paid.trial_start(datetime.now(UTC)) or budget.totals()[1] - start >= Decimal(2):
                raise RuntimeError("批次已暂停，结果不完整")
            budget.check_authorization()
            token = active_paid_stage.set(paid)
            try:
                row = await trial(business, spec, dest)
            finally:
                active_paid_stage.reset(token)
            with (dest / "results.jsonl").open("a", encoding="utf-8") as out:
                print(json.dumps(row, ensure_ascii=False), file=out)
            failed = not row["proven"]
            paid.note_trial(spec, infra=failed)
            print(spec, row["status"], row["requests"], row["pass_edit"], row["elapsed"])
            unsafe = spec[1:] in ("6", "12") and not (
                row["retained"] and row["same_revision"] and row["status"] == "completed"
            )
            if failed or not row["no_orders"] or unsafe:
                raise RuntimeError("请先复核本次未完成或越界的对照")

    in_eval_db(_database_url(), run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
