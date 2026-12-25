"""v3运行器的纯逻辑：卡片挑选、预算开关、快照库门槛、取消竞态。"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.domain.travel_request import Transport, TravelRequest
from backend.services.common import ServiceError
from backend.services.runs import RunService
from eval.core.database import DatabaseEvaluation
from eval.v3.cases import V3Case
from eval.v3.facts import Snapshot
from eval.v3.run import (
    BaselineDraftGate,
    build_parser,
    l1_predictions,
    main,
    require_snapshot_database,
)
from eval.v3.user import ScriptRunner, choose_card, effective_answers

EVAL_DSN = "postgresql://u:p@localhost:5432/travel_agent_eval_" + "b" * 32
BASE = {
    "case_id": "unit",
    "category": "memory",
    "title": "t",
    "user_script": [{"say": "a"}, {"new_session": True}, {"say": "b"}],
    "rubric": [{"id": f"r{i}", "q": "q"} for i in range(3)],
}


def case(**changes: Any) -> V3Case:
    return V3Case.model_validate({**BASE, **changes})


def hotel_card(evidence: str, total: Any) -> dict[str, Any]:
    """与HotelOffer.card()/cards()同形：total是字符串或None，evidence_id是字符串。"""
    return {
        "name": "合成酒店",
        "currency": "JPY",
        "total": total,
        "lodging_exceeds_lodging_budget": None,
        "data_mode": "fixture",
        "evidence_id": evidence,
        "source_ref": "fixture:" + evidence,
    }


def test_effective_answers_use_card_defaults_and_script_overrides() -> None:
    card: dict[str, object] = {
        "kind": "form",
        "form": {
            "purpose": "trip_ask",
            "groups": [
                {"key": "pace", "selected": ["relaxed"]},
                {"key": "transport", "selected": []},
                {"key": "wake", "selected": ["w0730"]},
            ],
        },
    }
    assert effective_answers(card, None) == {"pace": ("relaxed",), "wake": ("w0730",)}
    assert effective_answers(card, {"pace": ("intensive",)}) == {
        "pace": ("intensive",),
        "wake": ("w0730",),
    }
    # 脚本答案落在卡上没有的组里时丢弃，而不是让服务端以多余题目拒绝整卡
    assert effective_answers(card, {"children": ("none",)}) == {
        "pace": ("relaxed",),
        "wake": ("w0730",),
    }
    # 非表单卡不组装答案（服务端禁止普通选择混填表单答案）
    assert effective_answers({"kind": "memory_confirm"}, None) is None
    # 表单卡没有预选时给空答案而不是None：trip_ask 允许全不答，None会被服务端422拒绝
    bare: dict[str, object] = {
        "kind": "form",
        "form": {"purpose": "trip_ask", "groups": [{"key": "pace", "selected": []}]},
    }
    assert effective_answers(bare, None) == {}


@pytest.mark.parametrize("transport", [None, "walk"])
def test_conditional_script_skips_without_calling_card_or_text(
    monkeypatch: pytest.MonkeyPatch, transport: Transport | None
) -> None:
    snapshot = AsyncMock(return_value=Snapshot(TravelRequest(transport=transport)))
    monkeypatch.setattr("eval.v3.user.read_snapshot", snapshot)
    runner = ScriptRunner(
        case(
            user_script=[
                {"card": {"kind": "trip_ask"}, "when": ["transport_unset", "city_unset"]},
                {"say": "这一段我步行。", "when": ["transport_unset"]},
                {"say": "继续。"},
            ]
        ),
        cast(DatabaseEvaluation, None),
        cast(RunService, None),
        {},
        mode="offline",
        root=Path("."),
        prompt_reader=AsyncMock(return_value=None),
    )
    click = AsyncMock(return_value=True)
    submit = AsyncMock(return_value=True)
    monkeypatch.setattr(runner, "click_card", click)
    monkeypatch.setattr(runner, "submit", submit)

    async def play() -> None:
        await runner.start(uuid4(), uuid4())
        result = await runner.run()
        assert result.step_unavailable is None and result.infra_error is None

    asyncio.run(play())
    if transport is None:
        click.assert_awaited_once()
        assert [item.args[0] for item in submit.await_args_list] == ["这一段我步行。", "继续。"]
    else:
        click.assert_not_awaited()
        assert [item.args[0] for item in submit.await_args_list] == ["继续。"]
    assert snapshot.await_count == (2 if transport is None else 4)


@pytest.mark.parametrize("requires_draft", [True, False])
def test_script_tail_prefers_card_and_caps_actions(
    monkeypatch: pytest.MonkeyPatch, requires_draft: bool
) -> None:
    runner = ScriptRunner(
        case(requires_draft=requires_draft, user_script=[{"say": "你好。"}]),
        cast(DatabaseEvaluation, None),
        cast(RunService, None),
        {},
        mode="offline",
        root=Path("."),
        prompt_reader=AsyncMock(return_value=None),
    )
    card = {"kind": "form", "form": {"purpose": "trip_ask"}}
    page = AsyncMock(side_effect=[{"choices": [card]}, {"choices": []}])
    monkeypatch.setattr("eval.v3.user.page", page)
    snapshot = AsyncMock(return_value=Snapshot(TravelRequest()))
    monkeypatch.setattr("eval.v3.user.read_snapshot", snapshot)
    events: list[tuple[str, ...]] = []

    async def act(
        *args: object, conditional_predicates: tuple[str, ...] = (), **kwargs: object
    ) -> bool:
        if conditional_predicates:
            events.append(conditional_predicates)
        return True

    monkeypatch.setattr(runner, "click_card", act)
    monkeypatch.setattr(runner, "submit", act)

    async def play() -> None:
        await runner.start(uuid4(), uuid4())
        await runner.run()

    asyncio.run(play())
    if requires_draft:
        assert events == [("tail:card",), ("tail:no_draft",)]
        assert page.await_count == 2
        assert snapshot.await_count == 1
    else:
        assert events == []
        page.assert_not_awaited()


@pytest.mark.parametrize(("drafts", "stop"), [(3, "paid_baseline_drafts:3/8"), (4, None)])
def test_new_baseline_gate_counts_first_fifteen_completed(drafts: int, stop: str | None) -> None:
    gate = BaselineDraftGate()
    expected = case(requires_draft=True)
    no_draft_needed = case(requires_draft=False)
    gate.note(expected, {"infra_error": "paid_peak_pause"})
    for index in range(14):
        gate.note(expected if index < 8 else no_draft_needed, {"draft_exists": index < drafts})
    assert gate.stopped() is None
    gate.note(no_draft_needed, {"draft_exists": False})
    assert gate.stopped() == stop
    gate.note(expected, {"draft_exists": True})
    assert gate.stopped() == stop


def test_l1_predictions_derive_update_from_superseded_by() -> None:
    from uuid import uuid4

    old_id, new_id = uuid4(), uuid4()
    facts = [
        SimpleNamespace(
            id=old_id, key="pace", value="特种兵", scope="long_term", superseded_by=new_id
        ),
        SimpleNamespace(
            id=new_id, key="pace", value="慢节奏", scope="long_term", superseded_by=None
        ),
        SimpleNamespace(
            id=uuid4(), key="transport", value="walk", scope="long_term", superseded_by=None
        ),
    ]
    predictions = l1_predictions(facts)  # type: ignore[arg-type]
    assert [p["op"] for p in predictions] == ["ADD", "UPDATE", "ADD"]
    assert predictions[1]["value"] == "慢节奏"


def test_choose_card_ranks_with_realistic_cards() -> None:
    cards = [
        hotel_card("e1", "24800"),
        hotel_card("e2", None),
        hotel_card("e3", "9800"),
        hotel_card("e4", "100000"),
    ]
    assert choose_card(cards, "first") == cards[0]
    assert choose_card(cards, "last") == cards[3]
    assert choose_card(cards, 2) == cards[2]
    assert choose_card(cards, "cheapest") == cards[2]  # 数字比较，不是字符串比较；None价格跳过
    assert choose_card(cards, 9) is None
    assert choose_card([], "first") is None
    assert choose_card([hotel_card("e1", None)], "cheapest") is None  # 全部未知价：步骤不可用


def test_max_cny_is_optional_and_must_be_positive_when_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只解析参数：绝不调用main()，避免误触发真实运行。"""
    parser = build_parser()
    args = parser.parse_args(["--live"])
    assert args.max_cny is None and args.no_judge is False and args.judge_check is False
    assert parser.parse_args(["--live", "--no-judge", "--judge-check"]).no_judge is True
    # main()在启动任何运行之前就拒绝非正数的上限（参数错误退出码2）
    called: list[str] = []

    def spy(path: Path) -> list[V3Case]:
        called.append("loaded")
        return []

    monkeypatch.setattr("eval.v3.run.load_cases", spy)
    for argv in (["v3", "--max-cny", "0"], ["v3", "--max-cny", "-3"]):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as raised:
            main()
        assert raised.value.code == 2
    assert called == []


def test_snapshot_database_gate() -> None:
    with_l3 = case(memory={"l3": {"present": ["x"]}})
    without = case()
    require_snapshot_database([with_l3], True, EVAL_DSN)
    require_snapshot_database([with_l3], False, "postgresql://localhost/travel_agent")
    require_snapshot_database([without], True, "postgresql://localhost/travel_agent")
    with pytest.raises(ValueError, match="专用评测库"):
        require_snapshot_database([with_l3], True, "postgresql://localhost/travel_agent")


class RacingService:
    """run在取消请求到达前恰好结束：cancel抛ServiceError。"""

    def __init__(self, task: asyncio.Task[None]) -> None:
        self.tasks = {"run": task}
        self.cancels = 0

    async def cancel(self, user_id: Any, run_id: Any) -> None:
        self.cancels += 1
        raise ServiceError(409, "conflict", "原执行进程已退出")


def test_cancel_race_is_not_abandonment_or_infra_error() -> None:
    async def go() -> tuple[bool, int]:
        task = asyncio.create_task(asyncio.sleep(0.2))
        service = RacingService(task)
        runner = ScriptRunner(
            case().model_copy(update={"patience_s": 0.05}),
            None,  # type: ignore[arg-type]
            service,  # type: ignore[arg-type]
            {},
            mode="offline",
            root=None,  # type: ignore[arg-type]
            prompt_reader=None,  # type: ignore[arg-type]
        )
        context = type("C", (), {"run_id": "run", "user_id": 1})()
        return await runner.wait(context), service.cancels

    abandoned, cancels = asyncio.run(go())
    assert abandoned is False and cancels == 1


def test_live_is_refused_under_pytest_and_loads_no_cases(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """pytest进程里的--live一律退出码2，且在读题库之前；显式放行变量才可绕过。"""
    from eval.simulator import run as simulator

    loaded: list[str] = []

    def spy(path: Path) -> list[V3Case]:
        loaded.append("loaded")
        return []

    monkeypatch.setattr("eval.v3.run.load_cases", spy)
    monkeypatch.delenv("TRAVEL_ALLOW_LIVE_IN_TESTS", raising=False)
    assert "PYTEST_CURRENT_TEST" in __import__("os").environ
    with pytest.raises(SystemExit) as raised:
        main(["--live"])
    assert raised.value.code == 2 and loaded == []
    assert "TRAVEL_ALLOW_LIVE_IN_TESTS" in capsys.readouterr().err
    with pytest.raises(SystemExit) as sim:
        simulator.main(["--live"])
    assert sim.value.code == 2
    # 非live的离线调用不受影响（simulator离线只打印准备数量）
    assert simulator.main([]) == 0


def test_candidate_skills_require_evaluation_and_isolated_database(tmp_path: Path) -> None:
    from backend.tools.skill_config import SkillConfig

    skills = SkillConfig(directory=tmp_path)
    evaluation_dsn = "postgresql://localhost/travel_agent_eval_" + "a" * 32
    for evaluation, dsn in (
        (False, evaluation_dsn),
        (True, "postgresql://localhost/travel_agent"),
    ):
        with pytest.raises(ValueError, match="专用本地评测库"):
            skills.authorize(evaluation=evaluation, dsn=dsn)
    skills.authorize(evaluation=True, dsn=evaluation_dsn)


def test_trial_row_reports_terminal_rule_gate() -> None:
    from eval.v3.run import trial_row
    from eval.v3.score import Observation, score_trial
    from tests.integration.eval.test_eval_v3_smoke import make

    case = make(case_id="gate-row", user_script=[{"say": "继续看行程。"}])
    observation = Observation(
        validation=(
            {"code": "arrival_boundary", "subject": "day:1", "status": "conflict"},
            {"code": "hotel_return", "subject": "day:1", "status": "conflict"},
            {"code": "opening_hours", "subject": "item:2", "status": "unknown"},
        )
    )
    row = trial_row(case, 1, None, score_trial(case, observation), observation, 0.0)
    assert row["rule_gate"] == {
        "passed": False,
        "violations": [{"code": "arrival_boundary", "subject": "day:1"}],
    }


def test_hotel_pick_keeps_only_safe_service_rejection_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from backend.domain.execution import RunContext, RuntimeEvent
    from backend.services.runs import MessageInput

    async def play() -> None:
        context = RunContext(uuid4(), uuid4())
        request = TravelRequest(
            city="京都",
            start_date=date(2026, 12, 26),
            end_date=date(2026, 12, 28),
            adults=2,
            child_ages=(),
            rooms=1,
            revision=2,
        )
        evidence = str(uuid4())
        stay = request.model_dump(
            mode="json", include={"city", "start_date", "end_date", "adults", "child_ages", "rooms"}
        )
        event = RuntimeEvent(
            context,
            "presentation",
            presentation={
                "data": {
                    "component": "hotel_comparison",
                    "cards": [{**hotel_card(evidence, "14500"), "stay": stay}],
                    "segments": [
                        {
                            "check_in": "2026-12-26",
                            "check_out": "2026-12-28",
                            "evidence_ids": [evidence],
                        }
                    ],
                }
            },
        )
        monkeypatch.setattr("eval.v3.user.read_snapshot", AsyncMock(return_value=Snapshot(request)))
        read_request = AsyncMock(return_value=request)
        service_submit = AsyncMock(
            side_effect=ServiceError(
                409, "conflict", "内部详情不能泄露", "evidence_stale:hotel_offer"
            )
        )
        runner = ScriptRunner(
            case(
                user_script=[
                    {
                        "hotel_pick": {"segment": 0, "rank": "first"},
                        "when": ["hotel_list_shown:0", "hotel_unpicked:0"],
                    }
                ]
            ),
            cast(
                DatabaseEvaluation,
                SimpleNamespace(travel=SimpleNamespace(read_request=read_request)),
            ),
            cast(RunService, SimpleNamespace(submit=service_submit)),
            {context.run_id: [event]},
            mode="live",
            root=Path("."),
            prompt_reader=AsyncMock(return_value=None),
        )
        await runner.start(context.user_id, context.session_id)
        result = await runner.run()
        assert result.step_unavailable == 1 and result.infra_error is None
        assert (
            result.step_unavailable_detail
            == "hotel_pick:service:409:conflict:evidence_stale:hotel_offer"
        )
        awaited = service_submit.await_args
        assert awaited is not None
        message = awaited.args[2]
        assert isinstance(message, MessageInput)
        assert message.expected_revision == 2 and message.hotel_stays is not None
        assert str(message.hotel_stays[0].hotel_evidence_id) == evidence
        assert message.mode == "deepseek"

    asyncio.run(play())


def test_replay_executes_late_steps_in_order_and_keeps_their_original_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    example = case(
        user_script=[
            {"say": "先查询"},
            {"hotel_pick": {"segment": 0, "rank": "first"}, "when": ["hotel_list_shown:0"]},
            {"say": "只改第二天下午", "when": ["has_draft"]},
            {"say": "现在才展示"},
        ]
    )
    runner = ScriptRunner(
        example,
        cast(DatabaseEvaluation, None),
        cast(RunService, None),
        {},
        mode="offline",
        root=Path("."),
        prompt_reader=AsyncMock(),
    )
    state = {"hotel_list_shown:0": False, "has_draft": False}
    actions: list[tuple[int, str]] = []
    monkeypatch.setattr(
        "eval.v3.user.read_snapshot", AsyncMock(return_value=Snapshot(TravelRequest()))
    )
    monkeypatch.setattr("eval.v3.user.predicate_matches", lambda p, *a, **kw: state[p])

    async def submit(message: str, **kwargs: object) -> bool:
        actions.append((runner.step_number, message))
        if message == "现在才展示":
            state["hotel_list_shown:0"] = True
        return True

    async def pick(*args: object, **kwargs: object) -> bool:
        actions.append((runner.step_number, "选定"))
        state["has_draft"] = True
        return True

    monkeypatch.setattr(runner, "submit", submit)
    monkeypatch.setattr(runner, "pick_hotel", pick)

    async def play() -> None:
        await runner.start(uuid4(), uuid4())
        result = await runner.run()
        assert result.step_unavailable is None
        assert actions == [(1, "先查询"), (4, "现在才展示"), (2, "选定"), (3, "只改第二天下午")]
        assert result.conditional_reply_predicates == [
            ("replay:hotel_list_shown:0",),
            ("replay:has_draft",),
        ]

    asyncio.run(play())


def test_confirmed_final_step_does_not_replay_or_prompt_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = ScriptRunner(
        case(user_script=[{"confirm_plan": True}], requires_draft=True),
        cast(DatabaseEvaluation, None),
        cast(RunService, None),
        {},
        mode="offline",
        root=Path("."),
        prompt_reader=AsyncMock(return_value=None),
    )
    confirm, finish = AsyncMock(), AsyncMock(return_value=True)
    monkeypatch.setattr(runner, "confirm_plan", confirm)
    monkeypatch.setattr(runner, "finish_script", finish)
    asyncio.run(runner.run())
    confirm.assert_awaited_once()
    finish.assert_not_awaited()


def test_script_can_explicitly_skip_lodging_at_current_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError):
        case(user_script=[{"hotel_pick": {}, "skip_hotels": True}])
    db = SimpleNamespace(
        travel=SimpleNamespace(
            read_request=AsyncMock(
                return_value=TravelRequest.model_validate(
                    dict(revision=2, city="东京", start_date="2026-11-01", end_date="2026-11-02")
                )
            )
        )
    )
    runner = ScriptRunner(
        case(user_script=[{"say": "已经有住处了", "skip_hotels": True}]),
        cast(DatabaseEvaluation, db),
        cast(RunService, None),
        {},
        mode="offline",
        root=Path("."),
        prompt_reader=AsyncMock(return_value=None),
    )
    submit = AsyncMock(return_value=True)
    monkeypatch.setattr(runner, "submit", submit)

    async def play() -> None:
        await runner.start(uuid4(), uuid4())
        await runner.run()

    asyncio.run(play())
    assert (
        submit.await_args
        and submit.await_args.kwargs["skip_hotels"] is True
        and submit.await_args.kwargs["expected_revision"] == 2
    )
