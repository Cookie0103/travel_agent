from dataclasses import replace

import pytest
from sqlalchemy import URL

from backend.domain.execution import RunContext
from backend.services.sessions import DemoLogin
from backend.tools.contracts import ToolResult
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from scripts.live.quartet_worker import LINK, config
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.user_turn import start_turn

pytestmark = pytest.mark.integration


def test_only_direct_initial_write_can_supply_the_pending_revision(
    postgres_url: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        for arm in ("off", "on"):
            cfg = config(arm, LINK)
            for mode in (
                "direct",
                "confirm",
                "cancel",
                "future",
                "concurrent",
                "replay",
                "known",
                "interposed",
                "no_goals",
                "crossrun",
                "correct",
                "open",
                "foreign",
                "reuse",
                "unknown",
                "other_run",
                "cached",
            ):
                session = await b.sessions.new_session(user.user_id)
                root = RunContext(user.user_id, session.session_id)
                ctx = await start_turn(b.travel, root, "去京都，帮我排个行程。")
                tool = TravelToolExecutor(b.travel)
                tool.configure_skills(cfg, evaluation=True)
                write: dict[str, object] = {"expected_revision": 0, "set": {"city": "京都"}}
                if mode == "replay":
                    previous = TravelToolExecutor(b.travel)
                    previous.configure_skills(cfg, evaluation=True)
                    assert (
                        await previous.execute(ctx, "update_travel_request", write)
                    ).code is None
                assert (await tool.execute(ctx, "update_travel_request", write)).code is None
                state: dict[str, object] = {"expected_revision": 0, "goals": ["itinerary"]}
                if mode == "confirm":
                    state["confirm_details"] = True
                if mode == "cancel":
                    state = {"expected_revision": 0, "cancel": True}
                if mode == "future":
                    state["expected_revision"] = 2
                if mode == "concurrent":
                    assert (
                        await TravelToolExecutor(b.travel).execute(
                            ctx,
                            "update_travel_request",
                            {"expected_revision": 1, "set": {"adults": 2}},
                        )
                    ).code is None
                if mode == "interposed":
                    await tool.execute(ctx, "update_conversation_state", {"expected_revision": 1})
                if mode == "correct":
                    state["expected_revision"] = 1
                if mode == "open":
                    state["awaiting_field"] = "adults"
                if mode == "no_goals":
                    state = {"expected_revision": 0, "awaiting_field": "adults"}
                if mode == "known":
                    state["awaiting_field"] = "city"
                if mode == "foreign":
                    ctx = replace(
                        ctx, session_id=(await b.sessions.new_session(user.user_id)).session_id
                    )
                if mode == "crossrun":
                    ctx = await start_turn(b.travel, root, "先别改。")
                if mode == "unknown":
                    assert (await tool.execute(ctx, "unknown", {})).code == "blocked"
                if mode == "other_run":
                    assert (
                        await tool.execute(root, "update_conversation_state", state)
                    ).code == "blocked"
                if mode == "cached":
                    with monkeypatch.context() as m:
                        m.setattr(tool, "_cached", lambda *a: ToolResult({}, code="blocked"))
                        assert (
                            await tool.execute(ctx, "update_travel_request", write)
                        ).code == "blocked"
                result = await tool.execute(ctx, "update_conversation_state", state)
                if mode == "reuse":
                    assert result.code == ("conflict" if arm == "off" else None)
                    result = await tool.execute(ctx, "update_conversation_state", state)
                expected: str | None = "blocked" if mode in ("foreign", "crossrun") else "conflict"
                if mode == "correct" or arm == "on" and mode in ("direct", "open"):
                    expected = None
                if mode == "known" and arm == "on":
                    expected = "validation"
                assert result.code == expected, (mode, arm, result.detail)
                current = (await b.travel.business_context(root))["conversation"]
                assert isinstance(current, dict)
                assert bool(current["pending_tasks"]) == (
                    expected is None or mode == "reuse" and arm == "on"
                )

    in_eval_db(postgres_url, exercise)


@pytest.mark.parametrize("exc", [TimeoutError, OSError])
def test_failed_receipt_after_commit_never_issues_permit(
    postgres_url: URL, exc: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        session = await b.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)
        ctx = await start_turn(b.travel, root, "去京都，帮我排个行程。")
        tool = TravelToolExecutor(b.travel)
        tool.configure_skills(config("on", LINK), evaluation=True)

        async def fail(*args: object, **kwargs: object) -> None:
            raise exc

        with monkeypatch.context() as m:
            m.setattr(b.travel, "business_context", fail)
            result = await tool.execute(
                ctx, "update_travel_request", {"expected_revision": 0, "set": {"city": "京都"}}
            )
            assert result.code in ("timeout", "unavailable")
        assert (await b.travel.read_request(ctx)).revision == 1
        next_result = await tool.execute(
            ctx, "update_conversation_state", {"expected_revision": 0, "goals": ["itinerary"]}
        )
        assert next_result.code == "conflict"

    in_eval_db(postgres_url, exercise)


def test_existing_pending_tasks_survive_first_request_write(postgres_url: URL) -> None:
    async def exercise(b: DatabaseEvaluation) -> None:
        user = await b.sessions.create_demo_user(DemoLogin())
        session = await b.sessions.new_session(user.user_id)
        root = RunContext(user.user_id, session.session_id)
        ctx = await start_turn(b.travel, root, "请查酒店和行程。")
        old = ["hotel_comparison", "itinerary"]
        result = await TravelToolExecutor(b.travel).execute(
            ctx,
            "update_conversation_state",
            {"expected_revision": 0, "goals": old, "awaiting_field": "city"},
        )
        assert result.code is None
        ctx = await start_turn(b.travel, root, "京都。")
        tool = TravelToolExecutor(b.travel)
        tool.configure_skills(config("on", LINK), evaluation=True)
        assert (
            await tool.execute(
                ctx, "update_travel_request", {"expected_revision": 0, "set": {"city": "京都"}}
            )
        ).code is None
        response = await tool.execute(
            ctx,
            "update_conversation_state",
            {"expected_revision": 0, "goals": ["hotel_comparison"]},
        )
        assert response.code == "conflict" and "revision_stale" in response.detail
        current = (await b.travel.business_context(root))["conversation"]
        assert isinstance(current, dict) and current["pending_tasks"] == old

    in_eval_db(postgres_url, exercise)
