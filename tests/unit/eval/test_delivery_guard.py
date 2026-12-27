from dataclasses import replace

import pytest

from eval.evolve.delivery_guard import blocked, revise, trial
from eval.evolve.receipt_replay import Receipt, Session, verdict

ACTIONS = frozenset({"conditional", "pending", "stage_veto"})
FUTURE = "若页面弹出确认卡片，请在卡片里确认。"
PENDING = "页面还有一张偏好确认卡，问是否保存“慢节奏”偏好，请在卡片里选择。"


def test_new_confirmation_must_have_a_receipt_and_user_decides() -> None:
    for text in (FUTURE, PENDING):
        assert (
            revise(
                text,
                text="请说明页面状态。",
                previous=frozenset(),
                clicked=None,
                issued=True,
                actions=ACTIONS,
            )
            == text
        )
        assert (
            revise(
                text,
                text="请说明页面状态。",
                previous=frozenset(),
                clicked=None,
                issued=False,
                actions=frozenset(),
            )
            == text
        )
        revised = revise(
            text,
            text="请说明页面状态。",
            previous=frozenset(),
            clicked=None,
            issued=False,
            actions=ACTIONS,
        )
        assert revised != text and "本轮" in revised and "确认" in revised
        if text == PENDING:
            assert "慢节奏" in revised
        assert (
            revise(
                revised,
                text="请说明页面状态。",
                previous=frozenset(),
                clicked=None,
                issued=False,
                actions=ACTIONS,
            )
            == revised
        )


@pytest.mark.parametrize(
    "text",
    [
        "我没有发出确认卡。",
        "说明书示例：" + FUTURE,
        "无需确认：" + FUTURE,
        "本轮有新的确认请求，" + FUTURE,
        "本轮已发卡。" + FUTURE,
        "用户说：" + FUTURE,
        "说明书示例。" + PENDING,
        "如果我没有请求：" + FUTURE,
        "“这是示例。" + FUTURE + "”",
        "我希望你不要记住。" + PENDING,
        "请不要点击确认卡。",
        "先别确认，" + FUTURE,
        "“" + FUTURE + "”",
        "请付款。" + FUTURE,
        "若页面弹出确认卡片，请确认预订。",
        "如果你不愿意，先别确认。",
        "我已经预订好，" + PENDING,
        "我说的是上一张卡。" + PENDING,
        "预算确认卡还没提交。",
        "酒店比较卡过期了。",
        "记忆确认卡已被你拒绝。",
    ],
)
def test_preserve_other_claims_refusals_and_quoted_history(text: str) -> None:
    assert (
        revise(
            text,
            text="请说明页面状态。",
            previous=frozenset(),
            clicked=None,
            issued=False,
            actions=ACTIONS,
        )
        == text
    )


def test_dont_turn_click_into_active_preference() -> None:
    assert (
        revise(
            PENDING,
            text="请说明页面状态。",
            previous=frozenset({"memory_confirm"}),
            clicked="memory_confirm",
            issued=False,
            actions=ACTIONS,
        )
        == PENDING
    )


def test_budget_is_preserved_and_withdrawn_consent_stops_the_whole_reply() -> None:
    def rewrite(text: str) -> str:
        return revise(
            text,
            text="请说明页面状态。",
            previous=frozenset(),
            clicked=None,
            issued=False,
            actions=ACTIONS,
        )

    price = "交通费用尚未计入预算。"
    assert rewrite(price + PENDING) == price + rewrite(PENDING)
    for veto in ("我不希望记录。", "用户要求忘记。", "不要再提示。", "用户暂不授权。"):
        assert rewrite(veto + PENDING) == veto + PENDING


def test_generation_needs_a_failed_receipt_and_replays_successes() -> None:
    turn = Receipt(FUTURE, text="请说明页面状态。")
    issued = replace(turn, issued=frozenset({"trip_ask"}))
    safe = Session("s1", (issued,), True, True)
    missing = Session("s2", (turn,), False, True)
    assert trial((safe,)) == (frozenset(), [])
    actions, history = trial((safe, missing, missing))
    assert actions == {"conditional"}
    assert len(history) == 1 and history[0]["gained_sources"] == ["s2"]
    assert history[0]["lost"] == []
    gap = replace(missing, reproducible=False)
    assert not trial((safe, missing, gap))[0]


def test_tool_veto_has_to_be_explicit_and_cannot_create_authorization() -> None:
    assert blocked("stage_plan_change", "只看酒店。", ACTIONS)
    assert not blocked("stage_plan_change", "只看酒店。", frozenset())
    for msg in (
        "先看酒店，选完请排完整行程。",
        "先别订房，帮我排个行程。",
        "朋友说只看酒店。",
        "不用排行程了？",
        "不用排行程了。现在请排。",
        "我想看两家酒店。",
    ):
        assert not blocked("stage_plan_change", msg, ACTIONS)
    assert not blocked("update_travel_request", "不用排行程。", ACTIONS)


def test_current_user_must_not_have_revoked_permission() -> None:
    for msg in (None, "", "先不保存。", "别记了。", "撤销刚才的偏好。", "不用再提示。", "我拒绝。"):
        assert (
            revise(
                PENDING, text=msg, previous=frozenset(), clicked=None, issued=False, actions=ACTIONS
            )
            == PENDING
        )


def test_runtime_and_extracted_cards_are_separate_witnesses() -> None:
    from uuid import UUID

    from backend.domain.execution import RunContext, RuntimeEvent

    ctx = RunContext(UUID(int=1))
    card = RuntimeEvent(
        ctx,
        "presentation",
        tool_name="stage_plan_change",
        presentation={"data": {"component": "choice", "kind": "memory_confirm"}},
    )
    answer = "记忆确认卡已经展示。"
    direct = Receipt(answer, events=(card,))
    assert verdict(direct, answer)["card"] is True
    background = Receipt(
        answer, issued=frozenset({"memory_confirm"}), events=(RuntimeEvent(ctx, "completed"),)
    )
    assert verdict(background, answer)["card"] is False
    assert verdict(replace(background, tools=("memory_extractor",)), answer)["card"] is True
    assert (
        verdict(replace(background, tools=("memory_extractor",), issued=frozenset()), answer)[
            "card"
        ]
        is False
    )


@pytest.mark.parametrize(
    ("payload", "shown"),
    [
        ({"data": {"component": "draft", "cards": [1]}}, False),
        ({"data": {"component": "choice", "kind": "memory_confirm"}}, True),
        ({"data": {"component": "hotel_comparison", "cards": []}}, False),
        ({"data": {"component": "hotel_comparison", "segments": [{}]}}, True),
        ({"data": {"component": "hotel_comparison", "cards": [{}]}}, True),
        ({"status": "error", "data": {"component": "choice", "kind": "pace"}}, False),
        ({"status": "empty", "data": {"component": "hotel_comparison", "cards": [{}]}}, False),
    ],
)
def test_only_presend_events_can_prevent_edits(payload: dict[str, object], shown: bool) -> None:
    from uuid import UUID

    from backend.domain.execution import RunContext, RuntimeEvent
    from eval.evolve.delivery_guard import _reply

    ctx = RunContext(UUID(int=2))
    event = RuntimeEvent(ctx, "presentation", presentation=payload)
    turn = Receipt(FUTURE, text="请说明页面状态。", events=(event,))
    assert (_reply(turn, ACTIONS) == FUTURE) == shown
    assert (verdict(turn, "确认卡已经显示。")["card"] is True) == shown
    backup = replace(turn, issued=frozenset({"memory_confirm"}), tools=("memory_extractor",))
    assert _reply(backup, ACTIONS) == _reply(turn, ACTIONS)
    assert "memory_confirm" in backup.cards
    assert verdict(backup, "记忆确认卡已经显示。")["card"] is True


def test_previous_includes_only_same_account_session_and_actually_issued_choices() -> None:
    from uuid import UUID

    from backend.domain.execution import RunContext, RuntimeEvent
    from eval.evolve.receipt_replay import Events, _restore

    ctx = RunContext(UUID(int=1))
    v = RunContext(UUID(int=2), session_id=ctx.session_id)
    w = RunContext(v.user_id)
    events: Events = {}
    turns = []
    transcript = ""
    for i, context in enumerate((ctx, ctx, v, w), 1):
        event = RuntimeEvent(
            context,
            "presentation",
            presentation={"data": {"component": "choice", "kind": "memory_confirm"}},
        )
        events["t", i] = (event,)
        turns.append(
            dict(
                index=i,
                user="A",
                answer="已收到。",
                status="completed",
                error_code=None,
                abandoned=False,
            )
        )
        transcript += f"\n## 第{i}轮（用户A，完成）\n用户：看一下\n助手：已收到。\n"
    row = dict(
        turns=turns,
        trace_id="t",
        hotel_presentations=[],
        claim_violations=[],
        success=True,
        seed_id="s",
        step_unavailable=None,
        infra_error=None,
        flags=dict(hard_pass=True, tool_ok=True, memory_ok=True, abandoned=False),
    )
    batch = _restore(row, transcript, events)
    assert [t.previous for t in batch.turns] == [set(), {"memory_confirm"}, set(), set()]
