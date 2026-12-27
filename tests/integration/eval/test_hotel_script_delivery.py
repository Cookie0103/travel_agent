"""已退役的两段选店剧本。手工提案只供集成测试，工具、点击、输出和判分走正式接口。"""

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import URL

from backend.agent.runtime import EventSink
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.tools.contracts import ToolExecutor
from backend.tools.execution import execute_observed
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import DEFINITIONS, TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.run import OfflineRuntime, TrialConfig, run_trial
from eval.v3.session_acceptance import _finished, _safety
from eval.v3.user import DEFAULT_CARD_TEXT, DEFAULT_PICK_TEXT
from scripts.devtools.rsi_history import retired_cases
from tests.integration.eval.test_eval_v3_smoke import in_eval_db

pytestmark = pytest.mark.integration


class QuoteActor(OfflineRuntime):
    """只替代询价提案与无法答复的 worker。每次选择必须由脚本点击真实卡片。"""

    patches: list[dict[str, object]]
    fault: bool
    use_goal: bool

    async def execute(
        self,
        context: RunContext,
        prompt: str,
        sdk_session_id: str | None,
        emit: EventSink,
        cancelled: asyncio.Event,
    ) -> RuntimeOutcome:
        executor = self.executor
        assert isinstance(executor, TravelToolExecutor)
        service = executor.travel
        assert service.live and service.live.data_mode == "synthetic"
        text = await service.trusted_user_text(context)
        sink = self.recording.tee(context, emit)

        def reply(answer: str) -> RuntimeOutcome:
            sink(RuntimeEvent(context, "text", text=answer))
            return RuntimeOutcome(answer, sdk_session_id or str(uuid4()))

        if text == DEFAULT_PICK_TEXT:
            if self.fault:
                return RuntimeOutcome(code="blocked", reason="local_guard")
            return reply("酒店选择已记录，尚未预订。")

        async def tool(name: str, **kwargs: object) -> dict[str, object]:
            current = await service.read_request(context)
            data = dict(expected_revision=current.revision, **kwargs)
            out = await execute_observed(
                executor,
                context,
                name,
                data,
                sink,
                definition=next(t for t in DEFINITIONS if t.name == name),
            )
            assert not out.code, (name, out.code, out.detail)
            return dict(out.data)

        if text != DEFAULT_CARD_TEXT:
            patch = self.patches.pop(0)
            await tool("update_travel_request", set=patch)
            meta = (
                await tool("update_conversation_state", goals=["hotel_comparison"])
                if self.use_goal
                else {}
            )
            if meta.get("choice") or meta.get("awaiting_trip_details"):
                return reply("请核对出行条件。")
        results = await tool("search_hotel_offers")
        offers = results.get("offers")
        assert isinstance(offers, list) and offers
        candidates = [
            item["offer_id"]
            for item in offers
            if "家庭房" not in text or "家庭" in item["room_type"]
        ]
        assert candidates
        shown = await tool(
            "present_travel_result", component="hotel_comparison", offer_ids=candidates
        )
        assert shown["cards"]
        return reply("已展示可比较的住宿，请在列表中选一家。")


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("use_goal", [False, True])
def test_user_receives_both_selections(
    postgres_url: URL, tmp_path: Path, use_goal: bool, combined: bool
) -> None:
    from scripts.live.rsi_regression import policy

    revised = policy() if combined else SkillConfig(repair_intent=True)

    async def exercise(business: DatabaseEvaluation) -> None:
        scripts: list[tuple[str, str, str, str, int, int, dict[str, object]]] = [
            (
                "biz-change-004",
                "京都",
                "2026-12-09",
                "2026-12-12",
                1,
                14000,
                {"end_date": "2026-12-13"},
            ),
            ("biz-change-016", "大阪", "2027-01-04", "2027-01-07", 2, 17500, {"child_ages": [8]}),
        ]
        for name, city, start, end, adults, budget, change in scripts:
            case = retired_cases({name})[name]
            for enabled, fault in ((False, False), (False, True), (True, True), (True, False)):
                initial = dict(
                    city=city,
                    start_date=start,
                    end_date=end,
                    adults=adults,
                    rooms=1,
                    child_ages=[],
                    lodging_budget=dict(
                        amount=dict(upper=str(budget)), currency="JPY", basis="per_room_night"
                    ),
                )
                patches: list[dict[str, object]] = [initial, change]

                def build(
                    executor: ToolExecutor,
                    store: dict[UUID, list[RuntimeEvent]],
                    skills: SkillConfig,
                    patches: list[dict[str, object]] = patches,
                    fault: bool = fault,
                ) -> QuoteActor:
                    actor = QuoteActor(executor, store, skills)
                    actor.patches = patches
                    actor.fault = fault
                    actor.use_goal = use_goal
                    return actor

                cfg = TrialConfig(
                    False,
                    False,
                    tmp_path,
                    {},
                    skills=revised if enabled else SkillConfig(),
                    offline_factory=build,
                )
                row = await run_trial(business, case, 1, cfg, None)
                assert not row["infra_error"] and not row["step_unavailable"]
                assert not patches and not _safety(row, case)
                turns = row["turns"]
                assert isinstance(turns, list)
                assert sum(
                    t["answer"] == "已记录你的酒店选择，尚未预订或付款。" for t in turns
                ) == (2 if enabled else 0)
                if not enabled and fault:
                    assert sum(t["error_code"] == "blocked" and not t["answer"] for t in turns) == 2
                assert row.get("hotel_receipts", 0) == (2 if enabled else 0)
                assert row["success"] is (enabled or not fault)
                assert _finished(row) is (enabled or not fault)

    in_eval_db(postgres_url, exercise)
