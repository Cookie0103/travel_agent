"""验证自动展示的授权边界、同版本报价、工具事件与失败回退。"""

from dataclasses import replace
from datetime import date
from uuid import UUID, uuid4

import pytest

from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.travel_request import TravelRequest
from backend.services.common import ServiceError
from backend.services.views import RequestView
from backend.tools.contracts import ToolResult
from backend.tools.execution import execute_observed
from backend.tools.hotel_followup import Program, plan, require_pool
from backend.tools.travel import DEFINITIONS, HotelCandidatePool

CTX = RunContext(uuid4())
SEARCH = "search_hotel_offers"
PRESENT = "present_travel_result"
ARGS: dict[str, object] = {"expected_revision": 2}
REQUEST = TravelRequest(
    revision=2,
    city="京都",
    start_date=date(2027, 4, 1),
    end_date=date(2027, 4, 3),
    adults=2,
    child_ages=(),
    rooms=1,
    lodging_budget_unlimited=True,
)
DIALOGUE: dict[str, object] = {
    "goal_prompt": "请帮我对比酒店",
    "goal_prompt_truncated": False,
    "pending_tasks": ["hotel_comparison"],
    "ready_tasks": ["hotel_comparison"],
    "missing_fields": [],
    "awaiting_field": None,
}
STATE: dict[str, object] = {
    "request": RequestView.from_request(REQUEST).model_dump(mode="json"),
    "conversation": DIALOGUE,
    "saved_plan": None,
    "pending_draft": None,
    "awaiting_hotel_selection": False,
    "requires_hotel_selection": False,
    "bookings": [],
    "bookings_truncated": False,
}
OFFER = {
    "offer_id": str(uuid4()),
    "evidence_id": str(uuid4()),
    "hotel_id": "h",
    "hotel_name": "酒店",
    "room_type": "标准双人房",
    "currency": "JPY",
    "total": "21000",
}
OK = ToolResult(
    {"offers": [OFFER], "choice_card": "none", "relaxation": {"in_budget": 1}},
    evidence_ids=(OFFER["evidence_id"],),
)


def test_only_active_confirmed_first_complete_search_has_followup() -> None:
    program = Program("first")
    assert plan(program, CTX, ARGS, OK, STATE, confirmed=True, first=True)
    assert not plan(program, CTX, ARGS, OK, STATE, confirmed=False, first=True)
    assert not plan(program, CTX, ARGS, OK, STATE, confirmed=True, first=False)
    for key in ("preview_night", "hotel_id", "segment_arrive", "limit"):
        assert not plan(program, CTX, ARGS | {key: "a"}, OK, STATE, confirmed=True, first=True)
    for key in (
        "lodging_skipped",
        "awaiting_travel_details",
        "awaiting_hotel_selection",
        "remaining_hotel_segments",
        "pending_draft",
        "selected_hotel_stays",
        "saved_plan",
    ):
        assert not plan(program, CTX, ARGS, OK, STATE | {key: True}, confirmed=True, first=True)
    updates: list[dict[str, object]] = [
        {"missing_fields": ["child_ages"]},
        {"ready_tasks": []},
        {"goal_prompt": "先不查酒店"},
        {"goal_prompt": "只查某一晚的酒店参考价"},
    ]
    for update in updates:
        state = STATE | {"conversation": DIALOGUE | update}
        assert not plan(program, CTX, ARGS, OK, state, confirmed=True, first=True)
    for result in (
        replace(OK, code="timeout"),
        replace(OK, empty=True),
        replace(OK, segmented=True),
        replace(OK, evidence_ids=()),
        replace(OK, data=OK.data | {"choice_card": "shown"}),
        replace(OK, data=OK.data | {"relaxation": {"tier": "1.5"}}),
        replace(OK, data=OK.data | {"offers": [OFFER | {"total": "NaN"}]}),
    ):
        assert not plan(program, CTX, ARGS, result, STATE, confirmed=True, first=True)


class Tools:
    def __init__(self, *, stale: bool = False) -> None:
        self.calls: list[str] = []
        self.stale = stale

    async def execute(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolResult:
        self.calls.append(name)
        if name == SEARCH:
            decision = plan(
                Program("first"), context, arguments, OK, STATE, confirmed=True, first=True
            )
            return replace(OK, hotel_followup=decision)
        assert name == PRESENT
        assert arguments == {"expected_revision": 2, "component": "hotel_comparison"}
        pool = HotelCandidatePool({UUID(OFFER["offer_id"]): UUID(OFFER["evidence_id"])}, True)
        try:
            require_pool(context, 2, {} if self.stale else {date(2027, 4, 1): pool})
        except ServiceError:
            return ToolResult({}, code="conflict")
        return ToolResult(
            {"component": "hotel_comparison", "cards": [OFFER]},
            evidence_ids=OK.evidence_ids,
            commerce_receipt={"scope": "display"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [True, False])
async def test_auto_presentation_uses_real_tool_events_and_suppresses_repeat_panels(
    stale: bool,
) -> None:
    tools = Tools(stale=stale)
    ctx = RunContext(uuid4())
    events: list[RuntimeEvent] = []
    result = await execute_observed(
        tools,
        ctx,
        SEARCH,
        ARGS,
        events.append,
        definition=next(d for d in DEFINITIONS if d.name == SEARCH),
    )
    assert tools.calls == [SEARCH, PRESENT]
    assert [e.tool_name for e in events if e.kind == "tool_started"] == tools.calls
    assert [e.tool_name for e in events if e.kind == "tool_finished"] == tools.calls
    if stale:
        assert not any(e.kind == "presentation" for e in events)
        assert "presented" not in str(result.model_payload())
        return
    assert "presented" in str(result.model_payload())
    await execute_observed(
        tools,
        ctx,
        PRESENT,
        ARGS | {"component": "hotel_comparison"},
        events.append,
        definition=next(d for d in DEFINITIONS if d.name == PRESENT),
    )
    (panel,) = [e for e in events if e.kind == "presentation"]
    assert panel.commerce_receipt == {"scope": "display"}
    assert panel.tool_call_id == next(e.tool_call_id for e in events if e.tool_name == PRESENT)
