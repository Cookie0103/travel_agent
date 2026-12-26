"""只有本轮服务器验证的选店，且无待办时允许只回执。"""

from backend.tools.dispatch import receipt_only


def test_receipt_never_swallows_an_instruction_or_pending_task() -> None:
    dialogue: dict[str, object] = dict(
        goal_prompt="请比较住宿", pending_tasks=[], ready_tasks=[], goal_prompt_truncated=False
    )
    state: dict[str, object] = dict(selected_hotel_stays=[{"stay": 1}], conversation=dialogue)
    choice = "我选这家酒店。"
    assert receipt_only(state, choice)
    assert receipt_only(state, "就这家酒店吧") is False
    assert receipt_only(state, "我们选好了！")
    for text in [
        "",
        "先不选酒店。",
        "我选这家，请继续排行程",
        "我选这家酒店，改到明天。",
        "我选这家酒店？",
        "我已选齐各住宿段酒店，请保留已确认条件，按这些酒店统一规划每天行程：",
        "选好了，请更新行程草稿。",
    ]:
        assert not receipt_only(state, text)
    differences: list[dict[str, object]] = [
        dict(pending_tasks=["itinerary"]),
        dict(ready_tasks=["hotel_comparison"]),
        dict(goal_prompt="选好酒店后帮我规划路线"),
        dict(goal_prompt_truncated=True),
        dict(awaiting_field="child_ages"),
    ]
    for update in differences:
        assert not receipt_only(dict(state, conversation={**dialogue, **update}), choice)
    for key in [
        "pending_draft",
        "saved_plan",
        "lodging_skipped",
        "bookings",
        "remaining_hotel_segments",
        "requires_hotel_selection",
        "awaiting_travel_details",
    ]:
        assert not receipt_only({**state, key: True}, choice)
    assert not receipt_only(dict(state, selected_hotel_stays=[]), choice)
