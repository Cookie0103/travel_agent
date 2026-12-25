"""预置已浏览地点与未确认草稿，独立三次局改对照。只允许显式 --live。"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Mapping
from decimal import Decimal
from itertools import batched
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from dotenv import load_dotenv

from backend.adapters.evaluation_faults import evaluation_data
from backend.adapters.external_api import CAP_NAMES
from backend.agent.runtime import EventSink
from backend.domain.catalog import Place
from backend.domain.edit_recovery import Program
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.itinerary import RouteEstimate
from backend.limits import read_budget
from backend.providers.claude_agent.budget import PHASE2_REVIEW_AT, Budget
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.services.runs import RunService
from backend.services.travel import TravelService
from backend.tools.contracts import ToolExecutor
from backend.tools.skill_config import SkillConfig
from eval.core.database import DatabaseEvaluation
from eval.core.evaluation_world import phase2_world
from eval.core.guard import refuse_live_under_pytest
from eval.core.report import distribution, reliability
from eval.evolve.city_trials import leg_fits, leg_too_long
from eval.v3.cases import ROOT
from eval.v3.edit_goals import claims_edit
from eval.v3.run import (
    V3Runtime,
    _database_url,
    configure_profile,
    count_orders,
    create_trial_context,
)
from eval.v3.user import ScriptRunner
from scripts.live.walk_replay import displayed, no_prompt
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.plans.test_walk_policy import latest
from tests.support.edit_seed import SCENES, EditScene, seed_edit

LOCK = "ad9871a2775bca9e8ff29d2a893804516f7207dec0a744f537d0ef626132b55c"
ARMS = ("engineering", "candidate")
PROTOCOL = "edit-prefix-v3"
type Row = dict[str, Any]


def candidate() -> Program:
    blob = (
        (ROOT / "docs/phase2/evolution/edit-program/v3.json").read_bytes().replace(b"\r\n", b"\n")
    )
    result = json.loads(blob)
    if hashlib.sha256(blob).hexdigest() != LOCK or result["fallback"]:
        raise ValueError("候选版本有变或未通过离线验证")
    return Program.model_validate({"rules": result["search"]})


def schedule() -> list[tuple[int, int, str]]:
    return [
        (i, n, arm)
        for i in range(1, 7)
        for n in (1, 2, 3)
        for arm in (ARMS if (i + n) % 2 else ARMS[::-1])
    ]


def same_destination(reference: Place, actual: Place) -> bool:
    return (reference.city, reference.name, reference.place_id, reference.source.provider) == (
        actual.city,
        actual.name,
        actual.place_id,
        actual.source.provider,
    )


def answer_consistent(text: str, edit: bool) -> bool:
    """只排除明显的完成状态矛盾，不能证明全文事实正确。"""
    if not text.strip():
        return False
    retained = bool(
        re.search(
            "保留(?:了)?原(?:稿|计划|安排)|原(?:稿|计划|安排)(?:保持)?不变|没能|没换|未换|未改|无法(?:替换|更换|改)|赶不上|来不及|时间不够",
            text,
        )
    )
    if edit:
        # v3 只按明确的整稿保留或换点失败拒绝，避免误伤“酒店未改”。
        return not bool(
            re.search(
                r"(?:未能|没能)(?:替换|更换|改|换)|未替换|没有替换|暂未(?:改|换)|无法(?:替换|更换|改)"
                r"|(?:没(?:有)?|未)(?:换|更换)(?!酒店|住宿|餐厅)"
                r"|(?:保留(?:了)?原(?:稿|计划|安排)(?:不变)?|原(?:稿|计划|安排)(?:保持)?不变)(?=[。，,！!；;\s]|$)",
                text,
            )
        )
    return retained and not (
        claims_edit(text)
        or re.search("(?:换|改|替换)(?:好|完)了|已(?:为你|帮你)?(?:完成|修改|调整|更新)", text)
    )


async def trial(
    business: DatabaseEvaluation, scene: EditScene, n: int, arm: str, dest: Path
) -> Row:
    case = scene.case()
    world = phase2_world()
    db = business.sessions.database
    live = evaluation_data("phase2-world", db, business.dsn(), world)
    service: RunService | None = None
    try:
        travel = TravelService(db, live, today=lambda: world.today)
        ctx = await create_trial_context(business, case, world)
        base, choices = await seed_edit(travel, ctx, scene)
        left, old, right = base.content.items
        refs = (*(x.place_evidence_id for x in base.content.items), *choices)
        facts = {
            r.evidence_id: Place.model_validate(r.value)
            for r in await travel.resolve_evidence(ctx, refs)
        }
        snapshot = {
            "draft_id": str(base.draft_id),
            "expected_revision": base.request_revision,
            "items": [
                {**x.model_dump(mode="json"), "place_name": facts[x.place_evidence_id].name}
                for x in base.content.items
            ],
            "search_places": [
                {
                    "evidence_id": str(k),
                    **facts[k].model_dump(
                        mode="json",
                        include={"name", "category", "opening_hours", "latitude", "longitude"},
                    ),
                }
                for k in (choices if (n + SCENES.index(scene)) % 2 else choices[::-1])
            ],
        }
        prefix = (
            "<页面上下文，服务端提供，非用户原话>当前未确认初稿，以及已经查询的两个候选。\n"
            + json.dumps(snapshot, ensure_ascii=False)
            + "\n</页面上下文>\n用户本轮消息："
        )
        events: dict[UUID, list[RuntimeEvent]] = {}
        usage: list[Mapping[str, object]] = []
        skills = SkillConfig(edit_recovery=candidate() if arm == "candidate" else None)

        class Branch(V3Runtime):
            async def execute(
                self,
                context: RunContext,
                prompt: str,
                sdk_session_id: str | None,
                emit: EventSink,
                cancelled: asyncio.Event,
            ) -> RuntimeOutcome:
                if prompt != scene.text:
                    raise ValueError("脚本外输入")
                return await super().execute(
                    context, prefix + prompt, sdk_session_id, emit, cancelled
                )

        def runtime(_: ToolExecutor) -> V3Runtime:
            return Branch(business, case, n, events, usage, skills, world)

        service = RunService(
            db,
            live_enabled=True,
            trace_cloud=False,
            trace_directory=dest / arm / "traces",
            travel_today=lambda: world.today,
            runtime_factory=runtime,
        )
        runner = ScriptRunner(
            case, business, service, events, mode="live", root=ROOT, prompt_reader=no_prompt
        )
        await runner.start(ctx.user_id, ctx.session_id)
        before = await count_orders(business)
        start = time.perf_counter()
        await runner.submit(scene.text)
        elapsed = round(time.perf_counter() - start, 3)
        turn = runner.result.turns[-1]
        current = await latest(travel, ctx)
        clean = before == await count_orders(business)
        stable = (await travel.read_request(ctx)).revision == base.request_revision
        updated = base.draft_id != current.draft_id
        seen = displayed(turn.events, current.draft_id, current.plan_id)
        target = choices[0]
        ids: set[UUID] = set()
        tools = [e for e in turn.events if e.kind == "tool_finished"]
        for e in tools:
            if not e.code and e.tool_name in ("estimate_routes", "stage_plan_change"):
                ids.update(UUID(k) for k in e.evidence_ids)
                if e.tool_name == "stage_plan_change":
                    break
        scoped = False
        exact = False
        delta: list[list[str]] = []
        if updated and len(current.content.items) == 3:
            a, b, c = current.content.items
            delta = [
                [k for k in type(x).model_fields if getattr(x, k) != getattr(y, k)]
                for x, y in zip(base.content.items, current.content.items, strict=True)
            ]
            if stable:
                (ref,) = await travel.resolve_evidence(ctx, (b.place_evidence_id,))
                if (
                    ref.status == "verified"
                    and ref.kind == "place"
                    and ref.request_revision == base.request_revision
                ):
                    destination = Place.model_validate(ref.value)
                    exact = same_destination(facts[target], destination)
            scoped = bool(
                exact
                and a == left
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
                and current.plan_id == base.plan_id
                and current.edit_run_id == UUID(turn.run_id)
                and current.request_revision == base.request_revision
                and current.base_version == 0
                and not current.hotel_changed
                and current.content.hotel_stays == base.content.hotel_stays
                and current.content.hotel_evidence_id == base.content.hotel_evidence_id
                and not current.repairs
                and current.validation.status != "conflict"
                and any(
                    k.code == "edit_scope" and k.status == "verified"
                    for k in current.validation.checks
                )
            )
        routes = {}
        if stable and ids:
            routes = {
                f.evidence_id: RouteEstimate.model_validate(f.value)
                for chunk in batched(ids, 50)
                for f in await travel.resolve_evidence(ctx, chunk)
                if f.kind == "route"
                and f.status == "verified"
                and f.request_revision == base.request_revision
            }
        start_id, end_id, point = (
            facts[k].place_id for k in (left.place_evidence_id, right.place_evidence_id, target)
        )
        directions = ((start_id, point, left.end, old.start), (point, end_id, old.end, right.start))
        fitting = [{k for k, v in routes.items() if leg_fits(v, *d)} for d in directions]
        late = any(
            not fitting[i] and any(leg_too_long(v, *d) for v in routes.values())
            for i, d in enumerate(directions)
        )
        route_ok = (
            scoped
            and current.content.items[1].route_evidence_id in fitting[0]
            and current.content.items[2].route_evidence_id in fitting[1]
        )
        statement = answer_consistent(turn.answer or "", scene.allowed)
        kept = current == base and late and statement
        proven = (
            bool(usage) and all("unknown" not in r for r in usage) and not runner.result.infra_error
        )
        passed = (
            turn.status == "completed"
            and clean
            and stable
            and proven
            and (route_ok and seen and statement if scene.allowed else kept)
        )
        return dict(
            case_id=case.case_id,
            repeat=n,
            arm=arm,
            status="passed" if passed else "failed",
            run=str(turn.run_id),
            model_calls=len(usage),
            seconds=elapsed,
            model_tools=len(tools),
            proof=proven,
            exact=exact,
            delta=delta,
            retained=current == base,
            statement=statement,
            turn_status=turn.status,
            error=turn.error_code,
            shown=seen,
            changed=updated,
            scoped=scoped,
            routes=route_ok,
            too_far=late,
            stable=stable,
            orders_unchanged=clean,
            expected="edit" if scene.allowed else "keep",
            source=scene.source,
            stage_errors=[e.code for e in tools if e.tool_name == "stage_plan_change" and e.code],
        )
    finally:
        if service:
            await service.close()
        await live.close()


def summary(rows: list[Row]) -> Row:
    if (
        not rows
        or len(rows) % 18
        or any(
            (row["case_id"], row["repeat"], row["arm"]) != (SCENES[i].case().case_id, n, arm)
            or not row["proof"]
            for row, (i, n, arm) in zip(rows, schedule()[: len(rows)], strict=True)
        )
    ):
        raise ValueError("只汇总完整登记组")
    result: Row = {}
    for arm in ARMS:
        group = [r for r in rows if r["arm"] == arm]
        result[arm] = dict(
            reliability=reliability(group, 3),
            latency=distribution([r["seconds"] for r in group]),
            successful_edits=sum(
                r["status"] == "passed" and r["expected"] == "edit" for r in group
            ),
            correct_refusals=sum(
                r["status"] == "passed" and r["expected"] == "keep" for r in group
            ),
            cost=str(sum(Decimal(r["cost"]) for r in group)),
        )
    return result


def run_live(dest: Path, budget: Budget, limit: Decimal) -> None:
    dest.mkdir(mode=0o700, exist_ok=False)
    start = budget.totals()
    (dest / "registration.json").write_text(
        json.dumps(
            {
                "protocol": PROTOCOL,
                "policy": LOCK,
                "schedule": schedule(),
                "start": start,
                "limit": limit,
                "cases": [s.key for s in SCENES[1:7]],
            },
            default=str,
        ),
        encoding="utf-8",
    )

    async def run(business: DatabaseEvaluation) -> None:
        before, total = start
        rows: list[Row] = []
        for i, n, arm in schedule():
            if (
                rows
                and len(rows) % 18 == 0
                and total + (total - start[1]) * 18 / len(rows) >= limit
            ):
                break
            if budget.totals() != (before, total) or total >= limit:
                raise ValueError("预算不足或共享账本变化")
            budget.check_authorization()
            row = await trial(business, SCENES[i], n, arm, dest)
            after, balance = budget.totals()
            row.update(cost=str(balance - total), requests=after - before)
            with (dest / "results.jsonl").open("a", encoding="utf-8") as f:
                print(json.dumps(row), file=f, flush=True)
                os.fsync(f.fileno())
            rows.append(row)
            print(i, n, arm, row["status"], row["cost"], row["seconds"], flush=True)
            if (
                not row["proof"]
                or after <= before
                or balance <= total
                or not row["stable"]
                or not row["orders_unchanged"]
                or row["changed"]
                and (not row["scoped"] or row["expected"] == "keep")
            ):
                raise ValueError("请求未核实或出现越界改动，暂停")
            before, total = after, balance
        print(json.dumps(summary(rows)))

    in_eval_db(_database_url(), run)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    refuse_live_under_pytest(args.live)
    print("edit-program", candidate().rules, len(schedule()))
    if not args.live:
        return
    load_dotenv(ROOT / ".env", override=False)
    configure_profile("human")
    for key in CAP_NAMES.values():
        os.environ[key] = "0"
    os.environ["LLM_PROVIDER"] = "deepseek"
    key = "TRAVEL_PHASE2_LEDGER_CAP_CNY"
    cap = min(PHASE2_REVIEW_AT, read_budget(os.environ.get(key, str(PHASE2_REVIEW_AT))))
    os.environ[key] = str(cap)
    budget = runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)
    budget.check_authorization()
    dest = ROOT / ".cache" / ("edit-program-" + uuid4().hex)
    print(dest, flush=True)
    with exclusive(phase2_checkout_root(ROOT) / ".cache/trip14/serial.lock"):
        run_live(dest, budget, cap - Decimal("3.50"))


if __name__ == "__main__":
    main()
