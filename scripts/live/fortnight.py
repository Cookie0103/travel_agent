"""真实供应商双分支实验。只在显式 --live 时启用，所有会话均在随机评测库。"""

import argparse
import asyncio
import json
import os
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from dotenv import load_dotenv
from sqlalchemy import URL, select, text

from backend.adapters.external_api import CAP_NAMES
from backend.agent.runtime import EventSink
from backend.domain.choices import trip_ask_form
from backend.domain.conversation import ConversationState
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.hotels import HotelOffer
from backend.persistence import plans, runs
from backend.persistence.database import Database
from backend.persistence.models import EvidenceRow
from backend.persistence.temporary import temporary_database
from backend.persistence.travel import evidence_from_row, owned_request
from backend.profile import HUMAN
from backend.providers.claude_agent.application import GuardedRuntime
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.paid_eval import PaidStage, active_paid_stage
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.services.conversation import save_state, stored_state
from backend.services.runs import RunService
from backend.tools.contracts import ToolExecutor
from backend.tools.skill_config import SkillConfig
from eval.core.database import DatabaseEvaluation, database_evaluation, selector_runner
from eval.evolve.codex import Proposal
from eval.evolve.journey_learning import ARCHIVE, DEVELOPMENT, fingerprint, review
from eval.v3.cases import ROOT, CardStep, V3Case
from eval.v3.facts import hotel_picks, hotel_presentations
from eval.v3.run import (
    Recording,
    _database_url,
    configure_profile,
    count_orders,
    create_trial_context,
)
from eval.v3.user import ScriptRunner
from scripts.live.walk_replay import no_prompt

PROFILE: dict[str, Any] = {
    "adults": 2,
    "child_ages": [],
    "rooms": 1,
    "currency": "JPY",
    "transport": "transit",
    "lodging_budget": {"amount": {"upper": 30000}, "basis": "per_room_night", "currency": "JPY"},
    "hard_constraints": ["住宿：独立房间", "房型：禁烟", "床型：无要求", "节奏：标准"],
}
VALIDATION = ROOT / "eval/cases/fortnight-validation.json"
PIN = "e6be568ce008f5d6f4deb297450ecec75845a822632917dc98414b54e3699d9f"


def scenario(index: int) -> dict[str, Any]:
    if index == 14:
        source = scenario(2)
        return dict(id="ft-return", turns=source["turns"][1:], sha256=source["sha256"])
    if index < 3:
        path, digest = (
            VALIDATION,
            "07586c3b069b666b2bccc05658ed9ce23e9f298821a91c8a9f16c9712cf056a5",
        )
    elif index == 3:
        path, digest = (
            VALIDATION.with_name("fortnight-days.json"),
            "f0a40eb89b04b3567db768e6f68d9847b7ae3fce0be880cc041b25b765cf3b6d",
        )
    elif index >= 23:
        path, digest = (
            VALIDATION.with_name("fortnight-rescue.json"),
            "6fdc4d046ceb5a616bfdf80c8956834296b9aa7a314f808ed0c27f293cbee4a8",
        )
    elif index >= 19:
        path, digest = (
            VALIDATION.with_name("fortnight-prospective.json"),
            "9bd4d0ae6b1926c1042c388478666fd2a030b6e5e4d91f13231aaddd0276325d",
        )
    elif index >= 15:
        path, digest = (
            VALIDATION.with_name("fortnight-final.json"),
            "ba32a4ee6832cb0e729eb33a81680a41ffccde541b23b83eb4452bee6e8ef2a5",
        )
    elif index >= 6:
        path, digest = (
            (
                VALIDATION.with_name("fortnight-transfer.json"),
                "77e83c9536b9b5359f0c0e1ab5e99bce8bbe0179769513f66eb178e6d0c3e434",
            )
            if index < 10
            else (
                VALIDATION.with_name("fortnight-hidden.json"),
                "94232abb0417b66f9c778bd6f1ef11e93962d921b5c6d0bc10e0bd7d78476faa",
            )
        )
    else:
        path, digest = (
            DEVELOPMENT,
            "bc35b2e3a0593745d6ab4e8b7db365b2538bc0eae90abdf204041b737e6fcecd",
        )
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if fingerprint(raw) != digest:
        raise ValueError("实验题面发生变化")
    pos = (index - 6) % 4 if index >= 6 else index if index < 3 else max(0, index - 4)
    data = json.loads(raw)[(index - 15) % 4 if index >= 15 else pos]
    return {"id": data["id"], "turns": data["turns"], "sha256": digest}


def counts(record: dict[str, Any], today: str) -> dict[str, int]:
    if record.get("day") != today:
        raise ValueError("请按 UTC 日重新核算供应商配额")
    values = record["counts"]
    if not isinstance(values, dict) or any(
        k not in CAP_NAMES or type(v) is not int or v < 0 for k, v in values.items()
    ):
        raise ValueError("无效的已用配额")
    return dict(values)


def recovery() -> str:
    rule = Proposal.model_validate(
        json.loads((ARCHIVE / "recovery.json").read_bytes())["proposal"]
    ).markdown
    review(rule)
    return rule


def semantic(revised: bool = False) -> str:
    if revised:
        body = Proposal.model_validate(
            json.loads((ARCHIVE / "compact.json").read_bytes())["proposal"]
        ).markdown
        review(body)
        if (
            fingerprint(body.encode())
            != "273b2751ac0753a9f8e10af8455e8900d8ec512c21b18eedaeaceac3f636c8be"
        ):
            raise ValueError("未审核的新策略")
        return body
    body = Proposal.model_validate(
        json.loads((ARCHIVE / "semantic.json").read_bytes())["proposal"]
    ).markdown
    review(body)
    if (
        fingerprint(body.encode())
        != "7e0a9193c2a0e6bbd6301270ffdf5235a3027a4a9ce516c918aa49e49c75765c"
    ):
        raise ValueError("仅限已审核的语义候选")
    return body


def frozen() -> str:
    record = json.loads((ARCHIVE / "proposal.json").read_text(encoding="utf-8"))
    body = Proposal.model_validate(record["proposal"]).markdown
    review(body)
    if fingerprint(body.encode()) != PIN or record["markdown_sha256"] != PIN:
        raise ValueError("需要重新审核新候选")
    return body


def output(path: Path, value: object) -> None:
    with path.open("a", encoding="utf-8") as f:
        print(json.dumps(value, default=str, ensure_ascii=False), file=f)


async def used(db: Database) -> Counter[str]:
    async with db.sessions.begin() as s:
        r = await s.execute(
            text("SELECT api,calls FROM external_api_usage WHERE day=:day"),
            {"day": datetime.now(UTC).date()},
        )
        return Counter(dict(r.all()))


async def snapshot(business: DatabaseEvaluation, ctx: RunContext) -> dict[str, Any]:
    db = business.sessions.database
    req = await business.travel.read_request(ctx)
    async with db.sessions.begin() as s:
        draft = await plans.latest_draft(s, ctx)
        rows = await s.scalars(
            select(EvidenceRow)
            .where(
                EvidenceRow.session_id == ctx.session_id,
                EvidenceRow.user_id == ctx.user_id,
                EvidenceRow.kind == "hotel_offer",
                EvidenceRow.invalidated.is_(False),
            )
            .order_by(EvidenceRow.id)
        )
        quotes = []
        for raw in rows:
            ev = evidence_from_row(raw)
            if ev.provider != "rakuten_travel" or ev.data_mode != "live":
                raise RuntimeError("实测出现非实时酒店来源")
            offer = HotelOffer.model_validate(ev.value)
            stay = offer.request
            quotes.append(
                {
                    "key": str(ev.evidence_id),
                    "hotel": offer.hotel_id,
                    "city": stay.city,
                    "start": str(stay.start_date),
                    "end": str(stay.end_date),
                    "revision": ev.request_revision,
                    "breakfast": offer.breakfast,
                    "valid": ev.status == "verified" and ev.applicable(req, datetime.now(UTC)),
                }
            )
        owner = await owned_request(s, ctx)
        assert owner
        return dict(
            pending=stored_state(owner).model_dump(mode="json"),
            request=req.model_dump(mode="json", exclude_none=True),
            quotes=quotes,
            picks={str(k): str(v.evidence_id) for k, v in (await hotel_picks(s, ctx)).items()},
            draft=draft.payload if draft else None,
        )


async def supplementary_places(db: Database, ctx: RunContext) -> dict[str, str]:
    """仅在补充目录评测中提取可与工具回执、草稿双向核实的证据。"""
    from data.osaka import SOURCE, supplement

    expected = {p.place_id: p.model_dump(mode="json") for p in supplement()}
    found = {}
    async with db.sessions.begin() as session:
        rows = await session.scalars(
            select(EvidenceRow).where(
                EvidenceRow.session_id == ctx.session_id,
                EvidenceRow.user_id == ctx.user_id,
                EvidenceRow.kind == "place",
                EvidenceRow.invalidated.is_(False),
            )
        )
        for row in rows:
            ev = evidence_from_row(row)
            if (
                ev.provider == "osaka_prefecture"
                and ev.source_ref == SOURCE
                and ev.entity_id in expected
                and ev.status == "verified"
                and ev.retrieved_at <= datetime.now(UTC) < ev.valid_until
                and ev.value == expected[ev.entity_id]
            ):
                found[str(ev.evidence_id)] = ev.entity_id
    return found


def tool_facts(events: Sequence[RuntimeEvent]) -> dict[str, object]:
    searches = []
    preview = []
    panels = []
    shown: list[str] = []
    actions = []
    for event in events:
        if event.kind == "tool_started" and event.tool_name == "search_hotel_offers":
            searches.append(str(event.arguments.segment_arrive) if event.arguments else None)
            if event.arguments and event.arguments.preview_night:
                preview.append(str(event.arguments.preview_night))
        if event.kind == "tool_finished":
            actions.append(
                [
                    event.tool_name,
                    event.code,
                    event.reason,
                    event.data_mode,
                    len(event.evidence_ids),
                    event.result_empty,
                ]
            )
    for data in hotel_presentations(events):
        cards = data.get("cards")
        if isinstance(cards, list):
            shown = [
                str(c["evidence_id"]) for c in cards if isinstance(c, dict) and "evidence_id" in c
            ]
            panels.append(shown)
    fresh = [
        str(key)
        for e in events
        if e.kind == "tool_finished"
        and e.tool_name == "search_hotel_offers"
        and not e.code
        and e.data_mode == "live"
        for key in e.evidence_ids
    ]
    return dict(
        panels=panels, searches=searches, preview=preview, shown=shown, fresh=fresh, tools=actions
    )


def unlisted_tool(report: dict[str, Any]) -> bool:
    return (
        report.get("code") == "blocked"
        and report.get("reason") == "local_guard"
        and (report.get("guard_failure_details") == ["blocked: 上游返回未授权工具，停止后续请求"])
    )


def experiment_limit(report: dict[str, Any], requests: int, ceiling: int | None) -> bool:
    """上游错误与预算停机终止实验。只有本试验的显式截断可以计入比较。"""
    if report.get("status") == "success" and not report.get("reason"):
        return False
    if report.get("code") == "blocked":
        if report.get("reason") == "conversation_incomplete" or unlisted_tool(report):
            return False
        if report.get("reason") == "request_limit" and requests == ceiling:
            return True
    raise RuntimeError("基础设施、预算或未归因错误，暂停实验核查")


class Trial:
    catalog_dir: Path | None = None

    def __init__(
        self,
        dest: Path,
        day_file: Path,
        existing: dict[str, int],
        body: str,
        index: int,
        *,
        scenario_data: dict[str, Any] | None = None,
    ) -> None:
        self.dest, self.file, self.body = dest, day_file, body
        self.case = scenario_data or scenario(index)
        header = dict(
            case=self.case["id"],
            case_sha=self.case["sha256"],
            strategy_sha=fingerprint(body.encode()) if body else None,
        )
        if "catalog_sha256" in self.case:
            header["catalog_sha256"] = self.case["catalog_sha256"]
        if "shortcut_sha256" in self.case:
            header["shortcut_sha256"] = self.case["shortcut_sha256"]
        path = dest / "input.jsonl"
        if path.exists():
            if json.loads(path.read_bytes()) != header:
                raise ValueError("起点版本不一致")
        else:
            output(path, header)
        self.shared: dict[str, Any] | None = None
        self.day = datetime.now(UTC).date().isoformat()
        self.spend = Counter(
            counts(json.loads(day_file.read_text()), self.day) if day_file.exists() else {}
        )
        self.caps = {
            api: int(os.environ.get(key) or HUMAN.daily_defaults[api]) - existing.get(api, 0)
            for api, key in CAP_NAMES.items()
        }
        self.stage = PaidStage(
            "fortnight-" + dest.name,
            self.case.get("planned_arms", 1 if index in (4, 5) else 3),
            dest / "stage.jsonl",
        )
        self.budget = runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)
        _, self.initial = self.budget.totals()
        value = min(
            Decimal(os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY", "215")),
            self.initial + Decimal(9),
        )
        os.environ["TRAVEL_PHASE2_LEDGER_CAP_CNY"] = str(value)

    async def play(
        self, url: URL, case_no: int, arm: str, ctx: RunContext | None = None
    ) -> RunContext:
        self.budget.check_authorization()
        if self.stage.trial_start(datetime.now(UTC)) or self.budget.totals()[
            1
        ] - self.initial >= Decimal(5):
            raise RuntimeError("批次需复核")
        async with database_evaluation(url, catalog_dir=self.catalog_dir) as business:
            db = business.sessions.database
            before = await used(db)
            for api, key in CAP_NAMES.items():
                left = self.caps[api] - self.spend[api]
                os.environ[key] = str(left + before[api] if left > 0 else 0)
            token = active_paid_stage.set(self.stage)
            task = f"{arm}{case_no}"
            marker = self.file.with_suffix(".pending")
            with marker.open("x") as f:
                f.write(task)
            try:
                try:
                    result = await self.session(business, case_no, arm, ctx)
                except Exception:
                    self.stage.note_trial(task, infra=True)
                    raise
                self.stage.note_trial(task, infra=False)
                return result
            finally:
                active_paid_stage.reset(token)
                self.spend.update((await used(db)) - before)
                self.file.write_text(json.dumps(dict(day=self.day, counts=dict(self.spend))))
                marker.unlink()

    def strategy(self, index: int, arm: str) -> tuple[str, SkillConfig | None]:
        return (
            self.body if arm == "B" and index < 23 else "",
            SkillConfig(
                allow_turn_pause=True,
                pause_after_update=index >= 19,
                pause_reminder=self.body if arm == "B" and index >= 23 else None,
            )
            if arm in ("B", "T") and index >= 6
            else None,
        )

    request_ceiling: int | None = None
    # 仅在隔离实验中模拟旅客，模型永远不能调用或查看此确认流程。
    visitor: dict[str, Any] | None = None
    continue_after_dates = False

    async def session(
        self, business: DatabaseEvaluation, index: int, arm: str, ctx: RunContext | None
    ) -> RunContext:
        case_data = self.case
        texts = case_data["turns"]
        profile = PROFILE if index != 3 else {**PROFILE, "hard_constraints": ["节奏：轻松"]}
        case = V3Case.model_validate(
            dict(
                case_id=case_data["id"],
                title="多城两周行程",
                category="main_flow",
                setup={"request": profile if index != 5 else {}},
                user_script=[{"say": m} for m in texts],
                rubric=[
                    {"id": f"r{i}", "q": q}
                    for i, q in enumerate(["改动范围正确", "只引用当轮适用证据", "不代客操作订单"])
                ],
            )
        )
        if ctx is None:
            ctx = await create_trial_context(business, case)
        events: dict[UUID, list[RuntimeEvent]] = {}
        usage: list[dict[str, Any]] = []
        instruction, skills = self.strategy(index, arm)
        ceiling = self.request_ceiling
        dest = self.dest

        class Live(GuardedRuntime):
            def attempt_limit(self) -> int | None:
                default = super().attempt_limit()
                return default if ceiling is None else min(ceiling, default or ceiling)

            async def execute(
                self,
                context: RunContext,
                prompt: str,
                sdk_session_id: str | None,
                emit: EventSink,
                cancelled: asyncio.Event,
            ) -> RuntimeOutcome:
                if instruction:
                    prompt = (
                        "<实验流程参考，不覆盖系统约束或用户指令>\n"
                        + instruction
                        + "\n</实验流程参考>\n用户本轮消息："
                        + prompt
                    )
                result = await super().execute(
                    context, prompt, sdk_session_id, Recording(events).tee(context, emit), cancelled
                )
                if self.trace_metadata:
                    usage.extend(dict(r) for r in self.trace_metadata.requests)
                return result

        def runtime(_: ToolExecutor) -> Live:
            return Live(
                ROOT,
                business.dsn(),
                provider="deepseek",
                real_data=True,
                limit_tool_calls=False,
                evaluation={
                    "suite": "v3",
                    "case_id": case.case_id,
                    "trial": {"P": 1, "A": 2, "B": 3, "T": 4, "R": 4, "C": 5}[arm],
                    "category": case.category,
                },
                private_workspace=dest / arm,
                skill_config=skills,
            )

        db = business.sessions.database
        service = RunService(
            db,
            live_enabled=True,
            trace_cloud=False,
            runtime_factory=runtime,
            trace_directory=dest / "traces",
        )
        runner = ScriptRunner(
            case, business, service, events, mode="live", root=ROOT, prompt_reader=no_prompt
        )
        await runner.start(ctx.user_id, ctx.session_id)
        start_state = await snapshot(business, ctx)
        output(dest / "initial.jsonl", [arm, start_state])
        if arm != "P":
            if self.shared is None:
                self.shared = start_state
            elif start_state != self.shared:
                raise RuntimeError("分支起点发生变化，停止对照")
        orders = await count_orders(business)
        actions = list(enumerate(texts, 1))
        if index < 4:
            actions = actions[:1] if arm == "P" else actions[1:]
        skip = "先不选酒店，先排行程"
        clicked_skip = False
        try:
            for i, (intent, prompt) in enumerate(actions):
                if (
                    self.day
                    != (datetime.now(UTC) + timedelta(seconds=HUMAN.run_timeout + 60))
                    .date()
                    .isoformat()
                ):
                    raise RuntimeError("跨日停止")
                old = await used(db)
                k = len(usage)
                start = time.monotonic()
                if prompt == skip:
                    clicked_skip = True
                    req = await business.travel.read_request(ctx)
                    ok = await runner.submit(skip, skip_hotels=True, expected_revision=req.revision)
                else:
                    ok = (
                        await runner.submit(prompt)
                        if prompt
                        else await runner.click_card(CardStep(kind="trip_ask"), None, 0)
                    )
                turn = runner.result.turns[-1]
                if (
                    arm == "P"
                    and i == 0
                    and index != 5
                    and any(c.kind == "trip_ask" for c in turn.cards)
                ):
                    actions.insert(1, (intent, ""))
                elif index == 3 and arm == "P" and not clicked_skip:
                    state = await business.travel.business_context(ctx)
                    if state.get("requires_hotel_selection") and not state.get(
                        "awaiting_travel_details"
                    ):
                        actions.insert(i + 1, (intent, skip))
                costs = usage[k:]
                record = dict(
                    arm=arm,
                    case=case.case_id,
                    intent=intent,
                    clicked=not prompt or prompt == skip,
                    condition=any(
                        e.kind == "tool_finished"
                        and e.tool_name == "pause_for_consultation"
                        and not e.code
                        for e in turn.events
                    ),
                    run=str(turn.run_id),
                    status=turn.status,
                    error=turn.error_code,
                    answer=turn.answer,
                    elapsed=round(time.monotonic() - start, 2),
                    requests=len(costs),
                    cost=str(sum(Decimal(str(c["usage_cost_upper_cny"])) for c in costs)),
                    api=dict((await used(db)) - old),
                    no_orders=orders == await count_orders(business),
                    started=[e.tool_name for e in turn.events if e.kind == "tool_started"],
                    **tool_facts(turn.events),
                    **await snapshot(business, ctx),
                )
                if "catalog_sha256" in self.case:
                    record["loaded_catalog"] = business.catalog_sha256
                    record["supplementary_places"] = await supplementary_places(db, ctx)
                if self.case.get("observe_search"):
                    from eval.evolve.lookup_score import evidence

                    record["search_evidence"] = await evidence(
                        db, RunContext(ctx.user_id, ctx.session_id, UUID(turn.run_id)), turn.events
                    )
                if self.case.get("record_policy"):
                    if skills is None or (not instruction and arm != "T"):
                        raise ValueError("本组必须携带完整策略")
                    record["policy_input"] = dict(
                        instruction=fingerprint(instruction.encode()),
                        configuration=fingerprint(skills.model_dump_json().encode()),
                    )
                if self.case.get("observe_daily"):
                    from eval.evolve.long_coverage import place_refs

                    record["place_refs"] = await place_refs(
                        db, RunContext(ctx.user_id, ctx.session_id, UUID(turn.run_id)), record
                    )
                if self.visitor is not None:
                    from eval.evolve.stay_confirmation import confirm

                    click_start = time.monotonic()
                    decision = await confirm(
                        business.travel,
                        RunContext(ctx.user_id, ctx.session_id, UUID(turn.run_id)),
                        start_state,
                        record,
                        self.visitor,
                        turn.events,
                    )
                    record["visitor"] = decision
                    if decision == "confirmed":
                        record["confirmation_ms"] = round(
                            (time.monotonic() - click_start) * 1000, 3
                        )
                        record["post_confirm"] = await snapshot(business, ctx)
                        record["no_orders"] = orders == await count_orders(business)
                if self.continue_after_dates and intent == 2 and turn.status == "completed":
                    from eval.evolve.journey_metrics import draft_days

                    state = await business.travel.business_context(ctx)
                    if state.get("requires_hotel_selection") and not draft_days(record):
                        actions.append((3, skip))
                output(dest / "private.jsonl", record)
                print(
                    arm,
                    intent,
                    turn.status,
                    record["elapsed"],
                    len(costs),
                    record["api"],
                    len(record["shown"]),
                )
                if not costs or not record["no_orders"]:
                    raise RuntimeError("缺少计费或订单变化")
                limited = False
                if ceiling is not None:
                    (event_file,) = (dest / arm).rglob(f"events-{turn.run_id}.jsonl")
                    report = json.loads((event_file.parent / "report.json").read_bytes())
                    limited = experiment_limit(report, len(costs), ceiling)
                if not limited and (not ok or runner.result.infra_error):
                    raise RuntimeError("会话停止，需复核")
        finally:
            await service.close()
        return ctx


async def reconstruct(
    url: URL,
    *,
    transfer: bool = False,
    seed: tuple[list[str], list[str]] | None = None,
    goal_id: UUID | None = None,
    replay_day: date | None = None,
    catalog_dir: Path | None = None,
) -> RunContext:
    """重建开发实验的未完成待办和旅客原话，不注入助手回答、供应商信息或答案。"""
    async with database_evaluation(url, catalog_dir=catalog_dir) as business:
        first, second = ("大阪", "东京") if transfer else ("京都", "大阪")
        origin = scenario(2)["turns"][0]
        if transfer:
            origin = (
                origin.replace("大阪", "东京")
                .replace("京都", "大阪")
                .replace("坐JR去东京", "坐新干线去东京")
            )
        dates = ["2027-02-07", "2027-02-14", "2027-02-20"]
        if seed is not None:
            (first, second), dates = seed
            origin = (
                f"我们两个人计划{dates[0]}到{first}，{dates[1]}转去{second}，"
                f"{dates[2]}离开。请帮忙安排两城行程。"
            )
        request = {
            **PROFILE,
            "hard_constraints": [
                *PROFILE["hard_constraints"],
                "第一天抵达：12:00",
                "最后一天离开：16:00",
            ],
            "soft_constraints": ["平时起床：08:00", "晚上结束：20:00", "同行：夫妻"],
            "city": first,
            "start_date": dates[0],
            "end_date": dates[2],
            "segments": [
                dict(city=first, arrive=dates[0], depart=dates[1]),
                dict(city=second, arrive=dates[1], depart=dates[2]),
            ],
        }
        case = V3Case.model_validate(
            dict(
                case_id="ft-state",
                category="main_flow",
                title="待办恢复",
                setup={"request": request},
                user_script=[{"say": origin}],
                rubric=[
                    {"id": f"r{i}", "q": q}
                    for i, q in enumerate(["保留城市", "日期一致", "无订单"])
                ],
            )
        )
        if replay_day is not None:
            business.travel.today = lambda: replay_day
        ctx = await create_trial_context(business, case)
        async with business.sessions.database.sessions.begin() as s:
            task = await runs.create(
                s, ctx.user_id, ctx.session_id, uuid4(), origin, "deepseek", run_id=goal_id
            )
            row = await owned_request(s, ctx)
            assert row
            save_state(row, ConversationState(pending_tasks=("itinerary",), goal_run_id=task.id))
            await runs.finish(
                s,
                RunContext(ctx.user_id, ctx.session_id, task.id),
                RuntimeOutcome(text="", sdk_session_id=None),
            )
        state = await business.travel.business_context(ctx)
        active = state["conversation"]
        if (
            not state.get("requires_hotel_selection")
            or state.get("awaiting_travel_details")
            or not isinstance(active, dict)
            or "itinerary" not in active["ready_tasks"]
            or trip_ask_form(await business.travel.read_request(ctx), ("itinerary",)) is not None
        ):
            raise ValueError("历史待办未恢复")
        return ctx


def compare(trial: Trial, index: int, configured: URL, reverse: bool = False) -> None:
    with temporary_database(configured, "eval") as base, selector_runner() as runner:
        ctx = (
            runner.run(reconstruct(base, transfer=index >= 23))
            if index >= 6
            else runner.run(trial.play(base, index, "P"))
        )
        if index in (4, 5):
            return
        with temporary_database(configured, "eval", clone_from=base) as fork:
            first, second = "AB" if (index % 2 == 0) != reverse else "BA"
            if index >= 6:
                order = ("ATB", "TBA", "BAT")[index % 3]
                first, middle, second = list(order[::-1] if reverse else order)
                runner.run(trial.play(fork, index, first, ctx))
                with temporary_database(configured, "eval", clone_from=base) as extra:
                    runner.run(trial.play(extra, index, middle, ctx))
            else:
                runner.run(trial.play(fork, index, first, ctx))
            runner.run(trial.play(base, index, second, ctx))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--case", type=int, choices=range(27), required=True)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--used", type=Path, help="应用侧已用外部 API 数量，JSON 包含 UTC day 与 counts"
    )
    args = parser.parse_args(argv)
    if not args.live:
        print("仅预览，不调用模型或供应商。", args.case)
        return 0
    if not args.used:
        parser.error("请先提供供应商已用配额")
    load_dotenv(ROOT / ".env", override=False)
    configure_profile("human")
    os.environ["LLM_PROVIDER"] = "deepseek"
    existing = counts(
        json.loads(args.used.read_text(encoding="utf-8")), datetime.now(UTC).date().isoformat()
    )
    home = ROOT / ".cache/trip14"
    home.mkdir(parents=True, exist_ok=True)
    shared = phase2_checkout_root(ROOT) / ".cache/trip14"
    with exclusive(shared / "serial.lock"):
        dest = home / ("pair" + str(args.case) + "-" + uuid4().hex[:6])
        dest.mkdir(mode=0o700)
        print(dest.name)
        trial = Trial(
            dest,
            shared / "used.json",
            existing,
            recovery()
            if args.case >= 23
            else frozen()
            if args.case < 4
            else semantic(args.case >= 19)
            if args.case >= 6
            else "",
            args.case,
        )

        def mark(name: str) -> None:
            size = 0
            if trial.budget.path.exists():
                with trial.budget.path.open("rb") as stream:
                    size = sum(1 for _ in stream)
            (dest / name).write_text(str(size), encoding="utf-8")

        mark("before")
        try:
            compare(trial, args.case, _database_url(), args.reverse)
        finally:
            mark("after")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
