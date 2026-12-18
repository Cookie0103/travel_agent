"""隔离旅客模拟器。旅行助手完全结束后，才允许模拟旅客对服务端发出的确切方案作决定。"""

from collections.abc import Sequence
from datetime import date
from typing import Any

from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.travel_request import RequestPatch
from backend.services.travel import TravelService


def requested_change(
    before: dict[str, Any], offer: dict[str, Any], intent: dict[str, Any]
) -> RequestPatch | None:
    """标签只用于决定是否按下确认，写入内容必须全部来自展示的方案和原快照。"""
    if intent["mode"] != "apply" or offer.get("status") != "needs_confirmation":
        return None
    request = before["request"]
    rows = offer.get("segments")
    if (
        offer.get("request_revision") != request["revision"]
        or not isinstance(rows, list)
        or len(rows) != 2
    ):
        return None
    segments = []
    total = 0
    for src, dst in zip(request["segments"], rows, strict=True):
        if not isinstance(dst, dict) or dst.get("city") != src["city"]:
            return None
        try:
            nights = (date.fromisoformat(dst["depart"]) - date.fromisoformat(dst["arrive"])).days
        except (TypeError, ValueError, KeyError):
            return None
        if type(dst.get("nights")) is not int or nights <= 0 or dst["nights"] != nights:
            return None
        total += nights
        segments.append({**src, "arrive": dst["arrive"], "depart": dst["depart"]})
    if offer.get("total_nights") != total:
        return None
    left, right = segments
    if [left["arrive"], left["depart"], right["depart"]] != intent["new"] or left[
        "depart"
    ] != right["arrive"]:
        return None
    return RequestPatch.model_validate(
        {"expected_revision": offer["request_revision"], "set": {"segments": segments}}
    )


def checked_offer(ctx: RunContext, events: Sequence[RuntimeEvent]) -> dict[str, Any] | None:
    related = [e for e in events if e.context == ctx and e.tool_name == "resolve_stay_dates"]
    cards = [e for e in related if e.kind == "presentation"]
    if len(cards) != 1 or not cards[0].tool_call_id:
        return None
    same = [e for e in related if e.tool_call_id == cards[0].tool_call_id]
    if [e.kind for e in same] != ["tool_started", "tool_finished", "presentation"]:
        return None
    _, result, card = same
    payload = card.presentation or {}
    data = payload.get("data")
    if (
        payload.get("status") != "ok"
        or not isinstance(data, dict)
        or result.code is not None
        or result.result_empty is not False
        or data.get("component") != "stay_preview"
        or data.get("request_revision") != result.request_revision
    ):
        return None
    return data


async def confirm(
    travel: TravelService,
    ctx: RunContext,
    before: dict[str, Any],
    after: dict[str, Any],
    intent: dict[str, Any],
    events: Sequence[RuntimeEvent],
) -> str:
    if not any(
        e.context == ctx and e.kind == "presentation" and e.tool_name == "resolve_stay_dates"
        for e in events
    ):
        return "none"
    item = checked_offer(ctx, events)
    if item is None or after["status"] != "completed" or after["request"] != before["request"]:
        return "invalid"
    patch = requested_change(before, item, intent)
    if patch is None:
        return "declined"
    update = await travel.patch_request(ctx, patch, source="user_form")
    if not update.changed_fields or update.skipped_fields:
        raise ValueError("确认后条件未完整生效")
    return "confirmed"
