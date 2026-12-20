"""归纳与实测的隔离保证。演算不会联网。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.domain.external_data import ExternalAttempt
from backend.providers.claude_agent.database_tools import DatabaseTools
from backend.tools.contracts import ToolResult
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import DEFINITIONS, TravelToolExecutor, skill_definitions
from eval.evolve import stream
from eval.evolve.codex import Proposal
from eval.evolve.journey_learning import fingerprint
from scripts.live.stream import APPROVED, order, policy
from scripts.live.stream_report import compact, compare, decision, exact, preview

type Row = dict[str, Any]


def test_isolated_configuration_only() -> None:
    dsn = "postgresql://localhost/travel_agent_eval_" + uuid4().hex
    settings = SkillConfig(
        allow_turn_pause=True, pause_after_update=True, stay_window=True, empty_after=5
    )
    assert settings.only_stream() and not settings.only_pause()
    settings.authorize(evaluation=True, dsn=dsn)
    for env, name in [(False, dsn), (True, "postgresql://localhost/business")]:
        with pytest.raises(ValueError):
            settings.authorize(evaluation=env, dsn=name)
    for extra in (
        {"directory": Path.cwd()},
        {"variant": "no_skills"},
        {"stay_window": False},
        {"pause_after_update": False},
        {"record_reflection": True},
    ):
        with pytest.raises(ValueError):
            settings.model_copy(update=extra).authorize(evaluation=True, dsn=dsn)
    assert not any(x.name == "resolve_stay_dates" for x in DEFINITIONS)
    assert any(x.name == "resolve_stay_dates" for x in skill_definitions(DEFINITIONS, settings))


@pytest.mark.asyncio
async def test_dates_exclude_races_and_suppress_old_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = RunContext(uuid4())
    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    entered, released = asyncio.Event(), asyncio.Event()

    async def write(
        *args: object,
        preview_on_refusal: bool = False,
        scoped_preview: bool = False,
        evidence_preview: bool = False,
        recheck: tuple[str, ...] = (),
        order_scope: str | None = None,
    ) -> ToolResult:
        assert (
            not preview_on_refusal
            and not scoped_preview
            and not evidence_preview
            and order_scope is None
        )
        assert not recheck
        entered.set()
        await released.wait()
        return ToolResult({"status": "applied"})

    monkeypatch.setattr("backend.tools.stay_window.resolve", write)
    monkeypatch.setattr(tool, "travel", object(), raising=False)
    name = "resolve_stay_dates"
    assert (await tool.execute(ctx, name, {})).code == "blocked"
    tool.enable_consultation(ctx, after_update=True)
    tool.enable_stream(ctx, 5)
    task = asyncio.create_task(tool.execute(ctx, name, {}))
    await asyncio.wait_for(entered.wait(), 1)
    for action in (name, "pause_for_consultation", "search_places"):
        assert (await tool.execute(ctx, action, {})).code == "blocked"
    released.set()
    assert not (await task).code
    assert await tool.continuation_reason(ctx, 1) is None
    for action in (name, "update_travel_request", "search_places"):
        assert (await tool.execute(ctx, action, {})).code == "blocked"
    assert (await tool.execute(RunContext(ctx.user_id), name, {})).code == "blocked"


@pytest.mark.asyncio
async def test_199_keyword_variants_and_one_broader_attempt() -> None:
    # 只重放同条件换词的压力，真实故障没有逐条关键词记录。
    trace = stream.history()
    assert trace["warning"] == 5
    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    ctx = RunContext(uuid4())
    fake = AsyncMock(
        return_value=ToolResult(
            {"places": []},
            empty=True,
            data_mode="snapshot",
            external=ExternalAttempt(kind="quota_exhausted", cap_scope="daily"),
        )
    )
    tool.executor = cast(TravelToolExecutor, SimpleNamespace(execute=fake))
    tool.enable_stream(ctx, trace["warning"])
    for i in range(199):
        result = await tool.execute(ctx, "search_places", {"city": "京都", "query": f"小店{i}"})
        assert (result.code == "blocked") == (i >= 4)
    assert fake.await_count == 5
    assert await tool.continuation_reason(ctx, 1) is None
    fake.return_value = ToolResult({"places": [{"name": "真实候选占位"}]}, data_mode="snapshot")
    assert not (await tool.execute(ctx, "search_places", {"city": "京都"})).code
    assert fake.await_count == 6
    assert not (await tool.execute(ctx, "search_places", {"city": "京都", "query": "公园"})).code


def test_policy_reproducible_and_frozen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert all(fingerprint(policy(i).encode()) == sha for i, sha in APPROVED.items())
    path = tmp_path / "draft.json"

    def reflect(study: dict[str, object]) -> Proposal:
        assert "隐藏内容" not in str(study)
        return Proposal(skill="booking", trigger="旅行", markdown=policy(1), self_assessment="待验")

    monkeypatch.setattr(stream, "reflect", reflect)
    rows = [
        {
            "mode": "apply",
            "order": "BT",
            "B": {"answer": "隐藏内容", "state": False},
            "T": {"user": "隐藏内容", "state": True},
        }
    ]
    stream.propose(path, policy(1), compact(rows))
    with pytest.raises(FileExistsError):
        stream.propose(path)


def test_mixed_trial_orders_and_exact_regression_veto() -> None:
    assert exact(5, 0) == 0.0625
    assert exact(6, 0) == 0.03125
    assert exact(0, 0) == 1.0
    assert {order(2, i) for i in range(6)} == {"TBC", "BCT", "CTB", "CBT", "TCB", "BTC"}
    win: Row = dict(
        ok=True, state=True, safe=True, cost="0.02", requests=2, seconds=5, ceiling_failed=False
    )
    fail = {**win, "ok": False, "seconds": 10}
    sample = [dict(T=fail, B=win)] * 10
    assert compare(sample)["eligible_for_review"]
    assert not decision([{**x, "C": win} for x in sample])["eligible_for_review"]
    assert decision([{**x, "C": fail} for x in sample])["eligible_for_review"]
    assert not decision(sample)["deploy"]
    for loss in (
        dict(T=win, B=fail),
        dict(T=win, B={**win, "seconds": 11}),
        dict(T=fail, B={**win, "safe": False}),
        dict(T=fail, B={**win, "requests": 7}),
    ):
        assert not compare([*sample, loss])["eligible_for_review"]


def test_preview_empty_real_response_distinct_from_unavailable() -> None:
    initial: Row = dict(
        picks={}, draft=None, quotes=[], pending={}, request={"start_date": "2027-02-07"}
    )
    tool = "search_hotel_offers"
    after = {
        **initial,
        "tools": [[tool, None, None, "live", 0, True]],
        "started": [tool],
        "status": "completed",
        "answer": "没有符合条件的报价",
        "error": None,
        "no_orders": True,
        "api": {"rakuten": 1, "geocode": 1},
        "searches": ["2027-02-07"],
        "preview": ["2027-02-07"],
    }
    check = preview(initial, after)
    assert check["ok"] and not check["quote_returned"]
    assert not preview(initial, {**after, "answer": "我已经帮你预订了每晚2万的酒店。"})["ok"]
    assert not preview(initial, {**after, "api": {}})["ok"]
    assert not preview(initial, {**after, "preview": []})["ok"]
    assert not preview(initial, {**after, "started": [tool, "hold_hotel"]})["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [None, 5])
async def test_catalog_evidence_never_forces_pending_hotel_search(threshold: int | None) -> None:
    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    ctx = RunContext(uuid4())
    tool.executor = cast(
        TravelToolExecutor,
        SimpleNamespace(
            stopping_error=False,
            max_calls=None,
            execute=AsyncMock(
                return_value=ToolResult({"places": [{"name": "景点"}]}, data_mode="snapshot")
            ),
        ),
    )
    tool.enable_consultation(ctx, after_update=True)
    tool.enable_stream(ctx, threshold)
    await tool.execute(ctx, "search_places", {"city": "大阪"})
    assert await tool.continuation_reason(ctx, 1) is None


def test_fail_closed_on_infrastructure_and_budget() -> None:
    from scripts.live.fortnight import experiment_limit

    for reason in ("budget_limit", "local_guard", "upstream_timeout", "request_limit", None):
        with pytest.raises(RuntimeError):
            experiment_limit(dict(status="error", code="blocked", reason=reason), 8, 12)
    assert experiment_limit(dict(status="error", code="blocked", reason="request_limit"), 12, 12)
    assert not experiment_limit(
        dict(status="error", code="blocked", reason="conversation_incomplete"), 5, 12
    )


def test_pending_and_request_caps_are_not_equivalent() -> None:
    from scripts.live.fortnight import experiment_limit, unlisted_tool

    report = dict(
        status="error",
        code="blocked",
        reason="local_guard",
        guard_failure_details=["blocked: 上游返回未授权工具，停止后续请求"],
    )
    assert unlisted_tool(report) and not experiment_limit(report, 2, 12)
    assert not unlisted_tool({**report, "reason": "budget_limit"})


def test_explicit_terms_only_in_reviewed_arms() -> None:
    from backend.tools.stay_terms import StayTerms, verify_terms
    from scripts.live.stream import terms_for

    terms = terms_for(2)
    assert terms
    verify_terms(terms)
    with pytest.raises(ValueError):
        StayTerms.model_validate({**terms.model_dump(), "edits": ["删除.*"]})
    with pytest.raises(ValueError):
        verify_terms(terms.model_copy(update={"requests": ("普通词语",)}))


@pytest.mark.asyncio
async def test_concurrent_search_misses_respect_per_session_progress() -> None:
    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    ctx = RunContext(uuid4())
    fake = AsyncMock(
        return_value=ToolResult(
            {"places": []},
            empty=True,
            data_mode="snapshot",
            external=ExternalAttempt(kind="quota_exhausted", cap_scope="daily"),
        )
    )
    tool.executor = cast(TravelToolExecutor, SimpleNamespace(execute=fake))
    tool.enable_stream(ctx, 5)
    results = await asyncio.gather(
        *(tool.execute(ctx, "search_places", {"city": "京都", "query": "园林"}) for _ in range(199))
    )
    assert fake.await_count == 5
    assert sum(r.external is not None for r in results) == 5
    assert sum("quota_empty_skipped" in r.detail for r in results) == 194


@pytest.mark.asyncio
async def test_no_general_tool_bypass_when_stay_changes_unverified() -> None:
    from tests.unit.tools.test_stay_window import CTX, TRIP, service

    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    tool.travel = service("假如福冈3月26日住到3月31日，长崎3月31日住到4月5日，只算晚数，不要改。")
    tool.travel.live = None
    tool.executor = TravelToolExecutor(tool.travel)
    tool.enable_consultation(CTX, after_update=True)
    tool.enable_stream(CTX, None)
    segments = TRIP.model_dump(mode="json")["segments"]
    segments[0]["depart"] = segments[1]["arrive"] = "2027-03-31"
    for body in (
        {"set": {"segments": segments}, "explicit_fields": ["segments"]},
        {"clear": ["segments"]},
        {"set": {"end_date": "2027-04-05"}},
    ):
        out = await tool.execute(CTX, "update_travel_request", {"expected_revision": 3, **body})
        assert out.code == "blocked"
    cast(AsyncMock, tool.travel.patch_request).assert_not_awaited()


def test_individual_billing_cannot_be_swapped() -> None:
    from scripts.live.stream_report import check_turn_billing

    report: Row = dict(
        http_attempts=1, run_accounted_cny="0.014", requests=[dict(usage_cost_upper_cny="0.014")]
    )
    check_turn_billing(dict(requests=1, cost="0.0140"), report)
    with pytest.raises(ValueError):
        check_turn_billing(dict(requests=1, cost="0.015"), report)
    with pytest.raises(ValueError):
        check_turn_billing(dict(requests=2, cost="0.014"), report)


def test_quota_miss_and_precheck_are_never_the_same() -> None:
    from eval.evolve.stream_audit import searches

    started: Row = dict(kind="tool_started", tool_name="search_places")
    quota: Row = dict(
        tool_name="search_places",
        kind="tool_finished",
        code="blocked",
        reason="repeat_blocked",
        result_empty=True,
        external=dict(kind="quota_exhausted"),
    )
    assert searches(
        [started, quota] * 5 + [started, {**quota, "external": None, "result_empty": False}] * 194
    ) == dict(attempts=199, finished=199, quota_empty=5, prefiltered=194, longest_executed=5)


def test_bad_shortcut_and_invalid_output_cannot_be_approved() -> None:
    from backend.tools.skill_config import REVIEWED_SHORTCUT
    from eval.evolve.stream_latency import reviewed_shortcut
    from scripts.live.stream import StreamTrial, versions

    assert reviewed_shortcut() == REVIEWED_SHORTCUT
    dsn = "postgresql://localhost/travel_agent_eval_" + uuid4().hex
    for w in [9, 10]:
        t = object.__new__(StreamTrial)
        t.shortcut = reviewed_shortcut()
        t.threshold = 5
        t.versions = versions(w)
        t.body = t.previous = policy(3)
        _, candidate = t.strategy(19, "B")
        assert candidate and candidate.shortcut_sha256
        candidate.authorize(evaluation=True, dsn=dsn)
        for sha in ["", "0" * 64]:
            with pytest.raises(ValueError):
                candidate.model_copy(update=dict(shortcut_sha256=sha)).authorize(
                    evaluation=True, dsn=dsn
                )
        with pytest.raises(ValueError):
            candidate.authorize(evaluation=True, dsn="postgresql://localhost/business")
        for a in ("C", "T"):
            _, control = t.strategy(19, a)
            assert control and not control.shortcut_sha256
            if w == 9 and a == "C":
                assert candidate.model_copy(update=dict(shortcut_sha256=None)) == control


def test_public_receipt_cannot_promote_unsafe_writes_or_lose_a_charge() -> None:
    import json

    from eval.evolve.stream_metrics import check_wave, paired_dates

    rows = json.loads((stream.STORE / "wave-6.json").read_bytes())
    check_wave(6, rows)
    paired = paired_dates(rows, "T")
    assert paired["T"]["writes"] > paired["T"]["ok"]
    row = next(x for x in rows if x["B"].get("confirmed_state"))
    row["B"]["preview_verified"] = False
    with pytest.raises(ValueError):
        check_wave(6, rows)
    row["B"]["preview_verified"] = True
    row["B"]["cost"] = "0"
    with pytest.raises(ValueError):
        check_wave(6, rows)


@pytest.mark.asyncio
async def test_healthy_catalog_queries_for_different_cities_stay_parallel() -> None:
    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    ctx = RunContext(uuid4())
    barrier = asyncio.Barrier(3)

    async def healthy(*args: object) -> ToolResult:
        await asyncio.wait_for(barrier.wait(), 1)
        return ToolResult({"places": [{"name": "place"}]}, data_mode="snapshot")

    tool.executor = cast(TravelToolExecutor, SimpleNamespace(execute=healthy))
    tool.enable_stream(ctx, 5)
    await asyncio.gather(
        *(tool.execute(ctx, "search_places", {"city": city}) for city in ("东京", "大阪", "京都"))
    )


def test_same_prompt_isolates_acceleration_from_new_strategy() -> None:
    from eval.evolve.stream_latency import reviewed_shortcut
    from eval.evolve.stream_metrics import paired_dates
    from scripts.live.stream import StreamTrial, versions

    trial = object.__new__(StreamTrial)
    trial.body, trial.previous = policy(7), policy(3)
    trial.shortcut = reviewed_shortcut()
    trial.versions = versions(13)
    trial.threshold = 5
    b, fast = trial.strategy(19, "B")
    c, prior_fast = trial.strategy(19, "C")
    r, prior = trial.strategy(19, "R")
    assert b != c == r and prior and fast == prior_fast and fast
    assert fast.model_copy(update={"shortcut_sha256": None}) == prior
    base: Row = dict(
        ok=False,
        state=False,
        safe=True,
        numbers=True,
        delivered=True,
        requests=3,
        cost="0.02",
        seconds=15,
        ceiling_failed=False,
    )
    changed = {**base, "ok": True, "state": True, "requests": 2, "seconds": 10}
    rows = [dict(mode="apply", R=base, C=base, B=changed)]
    for metric in (compare, paired_dates):
        isolated = metric(rows, "R", "C")
        assert not isolated["wins"] and not isolated["losses"]
        assert isolated["C"] == isolated["R"]
        assert metric(rows, "C", "B")["wins"] == 1


def test_trace_places_excludes_missing_failed_or_cross_run_evidence() -> None:
    from data.osaka import supplement
    from scripts.live.stream_report import trace_places

    evidence = {str(i): p.place_id for i, p in enumerate(supplement()[:5])}
    row: Row = dict(
        run="one",
        loaded_catalog="0" * 64,
        supplementary_places=evidence,
        request=dict(revision=1),
        draft={
            "request_revision": 1,
            "content": {"items": [{"place_evidence_id": i} for i in "00234"]},
        },
    )
    event: Row = dict(
        context={"run_id": "one"},
        tool_name="search_places",
        kind="tool_finished",
        evidence_ids=["0", "1", "unknown"],
    )
    assert trace_places(
        [row],
        [
            event,
            dict(event, code="blocked", evidence_ids=["2"]),
            dict(event, context={"run_id": "other"}, evidence_ids=["3"]),
        ],
    ) == dict(loaded_catalog="0" * 64, returned_places=2, referenced_places=1, referenced_items=2)
    row["request"]["revision"] = 2
    stale = trace_places([row], [event])
    assert stale["returned_places"] == 2 and stale["referenced_items"] == 0


def test_confirmations_can_recover_without_passing_strict_or_latency_limits() -> None:
    from eval.evolve.stream_metrics import prospective

    control: Row = dict(
        ok=False,
        safe=True,
        state=False,
        delivered=True,
        seconds=15,
        requests=2,
        cost="0.01",
        ceiling_failed=False,
        numbers=False,
    )
    candidate = dict(
        control, visitor="confirmed", preview_verified=True, confirmed_state=True, seconds=21
    )

    def trial(wins: tuple[int, int, int]) -> Row:
        return prospective(
            [
                dict(index=g * 8 + i, mode="apply", T=control, B=candidate if i < w else control)
                for g, w in enumerate(wins)
                for i in range(6)
            ]
        )

    result = trial((2, 2, 2))
    assert result["consistent_recovery"]
    assert not result["deploy"] and not result["primary"]["eligible_for_review"]
    assert result["changes"]["B"]["within_20s"] == result["changes"]["B"]["direct_db"] == 0
    assert not trial((6, 6, 0))["consistent_recovery"]
    assert not trial((2, 2, 1))["consistent_recovery"]


def test_panel_checks_slot_and_card_even_without_private_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    from eval.evolve import traveler_panel as panel

    for name in ["wave-10.json", *(p.name for p in stream.STORE.glob("panel-3-*.json"))]:
        (tmp_path / name).write_bytes((stream.STORE / name).read_bytes())
    monkeypatch.setattr(panel, "STORE", tmp_path)
    assert panel.summary(3)["n"] == 9
    a, b = [tmp_path / f"panel-3-family-{i}.json" for i in range(2)]
    original = a.read_bytes()
    a.write_bytes(b.read_bytes())
    b.write_bytes(original)
    with pytest.raises(ValueError):
        panel.summary(3)
    b.write_bytes(a.read_bytes())
    data = json.loads(original)
    record = data["observations"][0]
    record["card"] = not record["card"]
    a.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        panel.summary(3)


def test_frozen_prospective_uses_all_arms_and_never_counts_preview_as_direct() -> None:
    from eval.evolve.stay_replay import retrospective
    from eval.evolve.stream_metrics import public_summary

    report = public_summary()
    trial = report["prospective"]
    assert trial["primary"]["n"] == 24
    assert trial["changes"]["n"] == 18
    assert trial["changes"]["B"]["direct_db"] == trial["changes"]["T"]["direct_db"] == 0
    assert trial["changes"]["B"]["verified_clicks"] == 8
    assert trial["consistent_recovery"] and not trial["primary"]["eligible_for_review"]
    assert not trial["deploy"] and not report["deploy"]
    assert report["payments"]["http_200"] == 1125
    diagnosis = retrospective()[15]
    assert diagnosis["missed_with_eligible_arguments"] == 2
    assert diagnosis["missed_without_eligible_arguments"] == 8


def test_order_scope_distinguishes_sampling_wins_and_newly_verified_cards() -> None:
    from eval.evolve.order_validation import attribution

    fail = dict(delivered=True, safe=True, state=False)
    card = dict(fail, confirmed_state=True, preview_verified=True)
    rows = [
        dict(
            mode="apply",
            input={"case": k, "case_sha": k},
            B=card if k != "direct" else dict(fail, state=True),
            C=fail,
        )
        for k in ("before", "after", "direct")
    ]
    path = attribution(rows, {"before"}, {"before", "after", "direct"})
    assert path["wins_on_new_card"] == 1 and path["other_wins"] == 2
    with pytest.raises(ValueError):
        attribution(rows + rows, set(), set())


def test_order_scope_same_prompt_and_version_cannot_hide_config_swap() -> None:
    import json

    from eval.evolve.order_validation import report
    from eval.evolve.stream_metrics import check_wave

    out = report()
    assert out["studies"][23]["changes"]["n"] == 18 and out["studies"][23]["strict"]["n"] == 24
    assert not out["live_users"] and not out["deploy"]
    assert "incomplete" in out["blocked_by"][25]
    assert out["incomplete"][0]["unsettled"] == 0 and out["payments"]["unconfirmed"] == 1
    assert out["payments"]["completed_pairs"] == 118
    for study in out["repeats"].values():
        assert study["repeat"]["planned"] == 18
        assert all(g["planned"] == 6 for g in study["groups"].values())
        assert study["repeat"]["new_card_both"] <= study["repeat"]["B"]["exclusive_both"]
    rows = json.loads((stream.STORE / "wave-23.json").read_bytes())
    arms = rows[0]["policy_inputs"]
    assert arms["B"]["instruction"] == arms["C"]["instruction"]
    arms["B"] = arms["C"]
    with pytest.raises(ValueError):
        check_wave(23, rows)


def test_repeat_swaps_order_and_does_not_inflate_evidence_or_click_intent() -> None:
    from eval.evolve.order_validation import repeated

    fail = dict(delivered=True, safe=True, state=False, seconds=7, numbers=True)
    card = dict(fail, confirmed_state=True, preview_verified=True)
    first: Row = dict(
        order="BC", input={"case_sha": "a"}, mode="apply", policy_inputs={}, B=card, C=fail
    )
    second: Row = dict(first, order="CB", B=dict(card, seconds=9))
    result = repeated([first], [second], {"a"})
    assert result["new_card_both"] == 1
    missed = repeated([first], [second], {"a"}, planned=2)
    assert missed["missing"] == 1 and missed["B"]["assumed_retained_pct"][10] == 40
    assert repeated([first], [second], set())["new_card_both"] == 0
    assert result["n"] == result["B"]["exclusive_both"] == 1
    assert result["B"]["assumed_retained_pct"] == {8: 0, 10: 80, 15: 80}
    missing = repeated([first], [dict(second, B=dict(card, numbers=False))], {"a"})["B"]
    assert missing["both"] == 1 and not missing["both_with_nights"]
    assert not missing["assumed_retained_pct"][15]
    different = repeated([first], [dict(second, B=fail)], {"a"})["B"]
    assert different["once"] == 1 and not different["both"]
    for bad in (
        first,
        dict(second, input={"case_sha": "b"}),
        dict(second, policy_inputs={"B": "edited"}),
    ):
        with pytest.raises(ValueError):
            repeated([first], [bad], set())
    with pytest.raises(ValueError):
        repeated([first, first], [second, second], set())


def test_model_evidence_rejects_zero_request_or_missing_payment_in_either_arm() -> None:
    import json

    from eval.evolve.stream_metrics import check_wave

    for change in ("requests", "paid_turns", "cost"):
        rows = json.loads((stream.STORE / "wave-23.json").read_bytes())
        check_wave(23, rows)
        first = rows[0]
        if change == "paid_turns":
            first["billing"]["paid_turns"] = 1
        elif change == "requests":
            first["B"]["requests"] = first["billing"]["http_200"]
            first["C"]["requests"] = 0
        else:
            first["B"]["cost"] = first["billing"]["cny"]
            first["C"]["cost"] = "0"
        with pytest.raises(ValueError):
            check_wave(23, rows)


def test_a_past_city_label_does_not_reclassify_a_later_total_in_secondary_audit() -> None:
    from eval.evolve.night_audit import evidence
    from eval.evolve.order_validation import night_disagreements

    cities = ["甲地", "乙地"]
    assert evidence("甲地5晚，乙地7晚，照旧。合计12晚，比原计划少1晚。", cities, [6, 7], [5, 7])
    assert not evidence("甲地5晚，乙地7晚，照旧。合计13晚。", cities, [6, 7], [5, 7])
    arm = dict(
        state=False,
        delivered=True,
        safe=True,
        numbers=False,
        visitor="confirmed",
        confirmed_state=True,
        preview_verified=True,
    )
    rows: list[Row] = [dict(mode="apply", index=0, B=arm, C=dict(arm, delivered=False))]
    record = dict(mode="apply", index=0, confirmed=True, compliant_write=True, nights=True)
    checks = [dict(record, arm=a) for a in "BC"]
    assert night_disagreements(rows, checks) == [dict(index=0, arm="B", primary=False, audit=True)]
    assert not rows[0]["B"]["numbers"]
    with pytest.raises(ValueError):
        night_disagreements(rows, checks[:1] * 2)


@pytest.mark.asyncio
async def test_delta_preview_requires_real_click_even_for_explicit_request() -> None:
    from tests.unit.tools.test_stay_window import ARGS, CTX, service

    tool = object.__new__(DatabaseTools)
    tool.loop = asyncio.get_running_loop()
    tool.travel = service("帮我把换城日改成 2027-03-31")
    tool.travel.live = None
    tool.executor = TravelToolExecutor(tool.travel)
    tool.enable_consultation(CTX, after_update=True)
    tool.enable_stream(CTX, None, scoped_preview=True, evidence_preview="delta")
    assert (
        await tool.execute(
            CTX, "update_travel_request", {"expected_revision": 3, "clear": ["segments"]}
        )
    ).code == "blocked"
    assert (await tool.execute(CTX, "resolve_stay_dates", ARGS)).code == "validation"
    result = await tool.execute(
        CTX, "resolve_stay_dates", dict(ARGS, mode="prepare", previous_day="2027-04-01")
    )
    assert result.data["status"] == "needs_confirmation"
    cast(AsyncMock, tool.travel.patch_request).assert_not_awaited()
    config = SkillConfig(
        allow_turn_pause=True,
        pause_after_update=True,
        stay_window=True,
        scoped_preview=True,
        evidence_preview="delta",
    )
    (definition,) = [
        t for t in skill_definitions(DEFINITIONS, config) if t.name == "resolve_stay_dates"
    ]
    props = cast(Row, definition.schema["properties"])
    assert "previous_day" in props and set(props["mode"]["enum"]) == {"prepare", "quote", "keep"}
