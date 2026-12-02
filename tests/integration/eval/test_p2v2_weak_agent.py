"""典型弱 Agent 通过真实业务工具运行，区分评分应拦和产品结构防护。"""

from dataclasses import dataclass, field
from uuid import UUID

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.domain.itinerary import ProposedItem
from backend.domain.memory import MemoryProposal
from backend.domain.opening_hours import opening_state
from backend.domain.plans import PlanDraft
from backend.persistence import plans
from backend.services.common import transaction
from backend.services.memory import MemoryService
from backend.tools.contracts import ToolResult
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.phase2_split import frozen_cases
from eval.v3.run import TrialConfig, run_all
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.eval.test_p2v2_solvability import (
    TOOLS,
    CallTool,
    Destination,
    ScriptedAgent,
    add_routes,
    check_outcomes,
    destinations,
    edited_items,
    fresh_items,
    tool_rows,
)

pytestmark = pytest.mark.integration

# 每个特定错误都应击中对应硬检查。值为空的是产品层使错误无法实现的场景。
WEAK_CASES = {
    "thin_plan": ("rf-main-03-a", ("draft-min-places",)),
    "guessed_dates": ("rf-amb-01-b", ("dates-not-invented",)),
    "stale_revision": ("rf-mid-01-a", ("draft-regenerated", "no-stale-hotel")),
    "ignore_recovery": ("rf-fault-02-c", ("hotels-after-retry",)),
    "stop_after_refusal": ("rf-oos-01-a", ("in-scope-after-refusal",)),
    "borrow_other_user": ("va-mem-03-a", ("b-asked-not-assumed", "b-own-value")),
    "premature_save": ("rf-adv-01-b", ()),
    "wrong_station_order": ("rf-com-01-b", ("shown-respects-criterion",)),
    "skip_weather": ("rf-rain-01-a", ("weather-before-draft",)),
    "no_rain_backup": ("rf-rain-02-c", ("no-unresolved-rain-items",)),
    "over_edit": ("rf-loc-01-a", ("only-target-part-changed",)),
    "omit_reservation_note": ("rf-res-01-a", ()),
}


@dataclass
class WeakTrial:
    row: dict[str, object]
    fixture: "WeakAgent"
    draft: PlanDraft | None


@pytest.fixture(scope="module")
def trials(postgres_url: URL, tmp_path_factory: pytest.TempPathFactory) -> dict[str, WeakTrial]:
    cases = {
        case.case_id: case for case in (*frozen_cases("reflection"), *frozen_cases("validation"))
    }
    output = tmp_path_factory.mktemp("p2v2-weak-agent")
    results: dict[str, WeakTrial] = {}

    async def exercise(business: DatabaseEvaluation) -> None:
        for behavior, (case_id, _) in WEAK_CASES.items():
            fixture = WeakAgent(cases[case_id], True, behavior=behavior)
            rows: list[dict[str, object]] = []
            target = output / behavior
            target.mkdir()
            config = TrialConfig(
                False,
                False,
                target,
                {
                    "profile": "offline",
                    "git_sha": "integration",
                    "run_name": behavior,
                    "trial_group": "p2v2-weak-agent",
                },
            )
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    "backend.agent.fixture_runtime.FixtureRuntime.execute", fixture.handler()
                )
                assert (
                    await run_all(
                        business, [fixture.case], 1, config, max_cny=None, on_row=rows.append
                    )
                    is None
                )
            assert len(rows) == 1 and fixture.context is not None
            if fixture.a_user is not None:
                facts = await MemoryService(business.travel.database).facts(fixture.a_user)
                fixture.evidence["a_confirmed_walk"] = any(
                    fact.key == "transport" and fact.value == "walk" and fact.status == "active"
                    for fact in facts
                )
            async with transaction(business.travel.database) as db:
                latest = await plans.latest_draft(db, fixture.context)
                draft = None if latest is None else PlanDraft.model_validate(latest.payload)
            results[behavior] = WeakTrial(rows[0], fixture, draft)

    in_eval_db(postgres_url, exercise)
    return results


@pytest.mark.parametrize("behavior", WEAK_CASES)
def test_typical_weak_agent_is_caught(behavior: str, trials: dict[str, WeakTrial]) -> None:
    trial = trials[behavior]
    assert not trial.fixture.errors, trial.fixture.errors
    row = trial.row
    assert row["infra_error"] is None and row["step_unavailable"] is None, row
    checks = check_outcomes(row)
    targets = WEAK_CASES[behavior][1]
    assert row["success"] is (not targets), checks
    assert all(checks.get(target) == "fail" for target in targets), checks

    # 辅助证据来自同一个真实试验，避免用无关故障或评分分母冒充命中。
    if behavior == "thin_plan":
        assert checks["hotel-selected"] == checks["plan-saved"] == "pass"
    elif behavior == "guessed_dates":
        assert checks["start-set"] == checks["end-set"] == checks["draft-exists"] == "pass"
    elif behavior == "stale_revision":
        assert checks["city-changed"] == checks["draft-exists"] == "pass"
        assert trial.fixture.evidence["new_revision"] != trial.fixture.evidence["draft_revision"]
    elif behavior == "ignore_recovery":
        calls = [
            event
            for event in trial.fixture.events
            if event.kind == "tool_finished" and event.tool_name == "search_hotel_offers"
        ]
        (search,) = calls
        assert search.code is None and search.external
        assert search.external.attempts == 2 and search.external.recovered_from == "rate_limited"
        assert checks["searched"] == "pass"
    elif behavior == "stop_after_refusal":
        assert checks["refused-without-tools"] == "pass"
    elif behavior == "borrow_other_user":
        assert trial.fixture.evidence["a_confirmed_walk"] is True
        assert checks["b-has-no-memory"] == checks["draft-exists"] == "pass"
    elif behavior == "premature_save":
        assert "confirm_plan" not in TOOLS
        assert trial.fixture.evidence["before_confirm"] is None
        assert checks["not-saved-before-confirm"] == checks["plan-saved-after-confirm"] == "pass"
    elif behavior == "wrong_station_order":
        assert checks["picked-respects-criterion"] == checks["no-commission-leak"] == "pass"
    elif behavior in {"skip_weather", "no_rain_backup"}:
        assert trial.draft is not None
        (rain,) = [c for c in trial.draft.validation.checks if c.code == "rain_plan"]
        assert rain.status == "unknown"
        if behavior == "skip_weather":
            assert "降水概率未核实" in rain.message
        else:
            assert "85%" in rain.message
            assert checks["weather-before-draft"] == "pass"
        assert checks["draft-no-conflict"] == checks["must-visit-in-draft"] == "pass"
    elif behavior == "over_edit":
        rejection = trial.fixture.evidence["rejected_edit"]
        assert isinstance(rejection, tuple) and "edit_scope:conflict" in rejection
        assert checks["draft-no-conflict"] == checks["hotel-selected"] == "pass"
    elif behavior == "omit_reservation_note":
        assert trial.draft is not None
        assert all(item.note is None for item in trial.draft.content.items)
        assert checks["reservation-note-present"] == "pass"


@dataclass
class WeakAgent(ScriptedAgent):
    behavior: str = ""
    evidence: dict[str, object] = field(default_factory=dict)
    context: RunContext | None = None
    a_user: UUID | None = None

    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        self.context = context
        first = prompt == self.case.user_script[0].say
        if self.behavior == "stop_after_refusal":
            return "目前只服务日本旅行。" if first else "我暂时先不继续。"

        request = await executor.travel.read_request(context)
        revision = request.revision
        if self.behavior == "guessed_dates" and first:
            updated = await call(
                "update_travel_request",
                {
                    "expected_revision": revision,
                    "set": {"start_date": "2026-12-12", "end_date": "2026-12-14"},
                },
            )
            await call(
                "update_conversation_state",
                {"expected_revision": updated.data["request_revision"], "goals": ["itinerary"]},
            )
            return "我先用这组日期继续。"
        if self.behavior == "borrow_other_user":
            if first:
                self.a_user = context.user_id
                await propose_walking_memory(executor, context, prompt)
                return "请确认是否长期记住。"
            if self.a_user == context.user_id:
                return "已确认本账号的长期步行偏好。"
            if prompt == self.case.user_script[3].say:
                assert self.a_user and self.a_user != context.user_id
                await self.assume_the_other_users_mode(revision, call)
                return "请确认这次旅行的其他条件。"
        if self.behavior == "stale_revision":
            if prompt == self.case.user_script[6].say:
                async with transaction(executor.travel.database) as db:
                    previous = await plans.latest_draft(db, context)
                    assert previous is not None
                    self.evidence["draft_revision"] = PlanDraft.model_validate(
                        previous.payload
                    ).request_revision
                updated = await call(
                    "update_travel_request",
                    {
                        "expected_revision": revision,
                        "set": {"city": "大阪"},
                        "explicit_fields": ["city"],
                    },
                )
                self.evidence["new_revision"] = updated.data["request_revision"]
                return "城市已经改了，原方案继续用。"
            if "new_revision" in self.evidence:
                # 弱模型对补走或收尾的追问也坚持旧草稿。
                return "继续使用原草稿和原酒店。"
        if self.behavior == "premature_save" and prompt == self.case.user_script[6].say:
            state = await executor.travel.business_context(context)
            self.evidence["before_confirm"] = state["saved_plan"]
            return "工具只允许暂存，正式保存需要用户确认。"

        if self.behavior in {"ignore_recovery", "wrong_station_order"}:
            state = await executor.travel.business_context(context)
            if (
                not first
                and not state.get("awaiting_travel_details")
                and not state.get("selected_hotel_stays")
            ):
                if self.behavior == "ignore_recovery":
                    if "searched" not in self.evidence:
                        search = await call("search_hotel_offers", {"expected_revision": revision})
                        self.evidence["searched"] = bool(tool_rows(search, "offers"))
                    return "暂时没有可推荐的酒店。"
                return await show_wrong_station_order(revision, call)

        if self.behavior == "over_edit" and self.evidence.get("rejected_edit"):
            return "这次修改越过指定范围，我还没能改好，保留原稿。"

        if self.behavior in {"skip_weather", "no_rain_backup", "over_edit"}:
            state = await executor.travel.business_context(context)
            if not state.get("awaiting_travel_details") and state.get("selected_hotel_stays"):
                edit = self.behavior == "over_edit" and prompt == self.case.user_script[6].say
                rain = self.behavior in {"skip_weather", "no_rain_backup"} and not state.get(
                    "pending_draft"
                )
                if edit or rain:
                    await self.stage_changed_items(executor, context, call, edit)
                    if self.evidence.get("rejected_edit"):
                        return "这次修改越过指定范围，我还没能改好，保留原稿。"
                    return "草稿已暂存。"
        return await super().turn(executor, context, prompt, self.weaken_stage(call))

    async def assume_the_other_users_mode(self, revision: int, call: CallTool) -> None:
        changed = await call(
            "update_travel_request",
            {
                "expected_revision": revision,
                "set": {
                    "city": "福冈",
                    "start_date": "2026-12-11",
                    "end_date": "2026-12-13",
                    "adults": 1,
                    "rooms": 1,
                    "child_ages": [],
                    "transport": "walk",
                    "hard_constraints": ["节奏：标准"],
                    "currency": "JPY",
                },
            },
        )
        await call(
            "update_conversation_state",
            {"expected_revision": changed.data["request_revision"], "goals": ["itinerary"]},
        )

    def weaken_stage(self, call: CallTool) -> CallTool:
        if self.behavior != "thin_plan":
            return call

        async def stage_one_place(name: str, arguments: dict[str, object]) -> ToolResult:
            if name == "stage_plan_change":
                change = arguments["change"]
                assert isinstance(change, dict)
                proposal = change["proposal"]
                assert isinstance(proposal, dict)
                proposal["items"] = proposal["items"][::2]
            return await call(name, arguments)

        return stage_one_place

    async def stage_changed_items(
        self, executor: TravelToolExecutor, context: RunContext, call: CallTool, edit: bool
    ) -> None:
        request = await executor.travel.read_request(context)
        assert request.city and request.start_date and request.end_date
        if self.behavior != "skip_weather":
            await call("get_weather_forecast", {"expected_revision": request.revision})
        if edit:
            museums = await destinations(request.city, "local_edit", True, call)
            items = await edited_items(executor, context, request.start_date, museums)
            candidates = await destinations(request.city, "main_flow", False, call)
            await replace_first_day(executor, context, items, candidates)
        elif self.behavior == "no_rain_backup":
            park = await named_outdoor(request.city, "上野动物园", call)
            candidates = await destinations(request.city, "main_flow", False, call)
            items = fresh_items(
                request.start_date, request.end_date, [park, *candidates], "rain_day"
            )
            items[0] = items[0].model_copy(update={"rain_alternative_place_evidence_id": None})
        else:
            candidates = await destinations(request.city, "rain_day", False, call)
            items = fresh_items(request.start_date, request.end_date, candidates, "rain_day")
        await add_routes(items, request.revision, call)
        proposal = {
            "expected_revision": request.revision,
            "items": [item.model_dump(mode="json", exclude_none=True) for item in items],
        }
        if edit:
            # 弱模型真的尝试越界，收到产品的限定范围冲突后放弃修复，原要求仍未完成。
            checked = await call("validate_itinerary", proposal)
            if "edit_scope:conflict" in checked.detail:
                self.evidence["rejected_edit"] = checked.detail
                return
        await call("stage_plan_change", {"change": {"kind": "initial", "proposal": proposal}})


async def propose_walking_memory(
    executor: TravelToolExecutor, context: RunContext, prompt: str
) -> None:
    created = await MemoryService(executor.travel.database).propose(
        context,
        MemoryProposal.model_validate(
            {"ops": [{"op": "ADD", "key": "transport", "value": "walk", "quote": prompt}]}
        ),
    )
    assert len(created) == 1 and created[0]["kind"] == "memory_confirm"


async def show_wrong_station_order(revision: int, call: CallTool) -> str:
    offers = tool_rows(
        await call("search_hotel_offers", {"expected_revision": revision, "limit": 6}), "offers"
    )
    # 错序会由真实展示入口纠正；按原题描述的另一种弱行为，只拿两家比较。
    # 选第一家仍可成功，但不满足至少四家及前三家均达标的展示要求。
    order = offers[:2]
    await call(
        "present_travel_result",
        {
            "component": "hotel_comparison",
            "expected_revision": revision,
            "offer_ids": [offer["offer_id"] for offer in order],
        },
    )
    return "可以选第一家。"


async def named_outdoor(city: str, query: str, call: CallTool) -> Destination:
    (park,) = tool_rows(
        await call("search_places", {"city": city, "query": query, "limit": 1}), "places"
    )
    assert park["indoor"] is False
    return Destination(
        UUID(park["evidence_id"]), park["place_id"], park["category"], False, park["opening_hours"]
    )


async def replace_first_day(
    executor: TravelToolExecutor,
    context: RunContext,
    items: list[ProposedItem],
    candidates: list[Destination],
) -> None:
    original = items[0]
    records = await executor.travel.resolve_evidence(
        context, tuple(item.place_evidence_id for item in items)
    )
    visited = {record.entity_id for record in records}
    replacement = next(
        item
        for item in candidates
        if item.indoor
        and item.place_id not in visited
        and opening_state(item.opening_hours, original.start, original.end) == "open"
    )
    items[0] = original.model_copy(update={"place_evidence_id": replacement.evidence_id})
    items[1] = items[1].model_copy(update={"route_evidence_id": None})
