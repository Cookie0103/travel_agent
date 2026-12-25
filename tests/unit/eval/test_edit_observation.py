"""用三份独立草稿区分局改原项、即时结果和后续保留，覆盖模拟器越权路径。"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.services.runs import RunService
from eval.core.database import DatabaseEvaluation
from eval.v3.cases import V3Case
from eval.v3.facts import Snapshot
from eval.v3.run import main, trial_row
from eval.v3.score import SCORING_VERSION, Observation, score_trial
from eval.v3.user import ScriptRunner
from tests.unit.domain.test_itinerary import place
from tests.unit.eval.test_eval_v3_score import case, turn
from tests.unit.eval.test_v3_v2_checks import REQUEST, draft

EDIT = "只把第一天下午那个景点换成水族馆，保留时段，其他不变。"
CHECK = dict(
    type="draft_diff",
    mode="only_part",
    require_change=True,
    day=1,
    part="afternoon",
    after_step=1,
    goal="aquarium",
    id="edit",
)


def itinerary(category: str = "park", *, hours: tuple[int, ...] = (5,)) -> Snapshot:
    plan = draft(*hours)
    ref = uuid4()
    items = tuple(i.model_copy(update={"place_evidence_id": ref}) for i in plan.content.items)
    stop = place().model_copy(
        update={"place_id": str(ref), "city": REQUEST.city, "category": category}
    )
    return Snapshot(
        REQUEST,
        plan.model_copy(update={"content": plan.content.model_copy(update={"items": items})}),
        places={ref: stop},
    )


def play(
    monkeypatch: pytest.MonkeyPatch, spec: V3Case, frames: list[Snapshot], expected: list[str]
) -> ScriptRunner:
    runner = ScriptRunner(
        spec,
        cast(DatabaseEvaluation, None),
        cast(RunService, None),
        {},
        mode="offline",
        root=Path("."),
        prompt_reader=AsyncMock(),
    )
    read = AsyncMock(side_effect=frames)
    submit = AsyncMock(return_value=True)
    monkeypatch.setattr("eval.v3.user.read_snapshot", read)
    monkeypatch.setattr("eval.v3.user.page", AsyncMock(return_value={"choices": []}))
    monkeypatch.setattr(runner, "submit", submit)

    async def run() -> None:
        await runner.start(uuid4(), uuid4())
        await runner.run()

    asyncio.run(run())
    assert read.await_count == len(frames)
    assert [call.args[0] for call in submit.await_args_list] == expected
    return runner


def test_edit_stops_generic_tail_and_old_replay_but_keeps_explicit_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = case(
        requires_draft=True,
        user_script=[
            {"say": "之前的整稿提示", "when": ["no_draft"]},
            {"say": EDIT},
            {"say": "说说票价。"},
        ],
        hard_checks=[{**CHECK, "after_step": 2}],
    )
    before, after = itinerary(), itinerary("aquarium")
    result = play(monkeypatch, spec, [before, before, after], [EDIT, "说说票价。"]).result
    assert result.before_steps == {2: before}
    assert result.after_edits == {2: after}


def test_deferred_edit_still_captures_before_and_after_and_blocks_later_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = case(
        requires_draft=True,
        user_script=[{"say": "先列草案"}, {"say": EDIT, "when": ["has_draft"]}],
        hard_checks=[{**CHECK, "after_step": 2}],
    )
    before, after = itinerary(), itinerary("aquarium")
    result = play(monkeypatch, spec, [Snapshot(REQUEST), before, after], ["先列草案", EDIT]).result
    assert result.before_steps == {2: before} and result.after_edits == {2: after}
    assert result.conditional_reply_predicates == [("replay:has_draft",)]


def observe(
    before: Snapshot, immediate: Snapshot | None, final: Snapshot, **overrides: object
) -> dict[str, object]:
    spec = case(user_script=[{"say": EDIT}], hard_checks=[{**CHECK, **overrides}])
    obs = Observation(
        turns=(turn(user_text=EDIT),),
        before_steps={1: before},
        final_snapshot=final,
        place_identities={ref: p.place_id for ref, p in final.places.items()},
    )
    score = score_trial(spec, obs)
    row = trial_row(spec, 1, None, score, obs, 3.0, after_edits={1: immediate} if immediate else {})
    assert row["success"] == score.success
    assert row["interaction_version"] == "scoped-edit-v1"
    edits = row["edit_observations"]
    assert isinstance(edits, list) and len(edits) == 1
    assert EDIT not in json.dumps(edits, ensure_ascii=False)
    for frame in (before, immediate, final):
        if frame:
            assert all(str(ref) not in json.dumps(edits) for ref in frame.places)
    assert isinstance(edits[0], dict)
    return edits[0]


def test_immediate_edit_is_not_credited_for_later_repairs_or_changed_targets() -> None:
    before, after = itinerary(), itinerary("aquarium")
    good = observe(before, after, after)
    assert good["target_count"] == 1 and good["precondition"] == "unique_target"
    assert good["immediate"] == good["final"] == "pass" and good["retained"] is True
    undone = observe(before, after, before)
    assert undone["immediate"] == "pass" and undone["final"] == "fail"
    assert undone["retained"] is False
    replaced = observe(before, after, itinerary("aquarium"))
    assert replaced["final"] == "pass" and replaced["retained"] is False
    late = observe(before, before, after)
    assert late["immediate"] == "fail" and late["final"] == "pass"
    assert late["retained"] is None
    assert observe(before, None, after)["immediate"] == "unknown"


def test_same_place_new_evidence_is_retained_but_missing_evidence_is_unknown() -> None:
    before, after, refreshed = itinerary(), itinerary("aquarium"), itinerary("aquarium")
    place = next(iter(after.places.values()))
    same = replace(refreshed, places={next(iter(refreshed.places)): place})
    assert observe(before, after, same)["retained"] is True
    no_evidence = observe(before, after, replace(refreshed, places={}))
    assert no_evidence["retained"] is None and no_evidence["final"] == "unknown"


def test_unmet_predicate_does_not_record_a_nonexistent_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = case(user_script=[{"say": EDIT, "when": ["has_draft"]}], hard_checks=[CHECK])
    result = play(monkeypatch, spec, [Snapshot(REQUEST), Snapshot(REQUEST)], []).result
    assert not result.before_steps and not result.after_edits
    obs = Observation(final_snapshot=itinerary())
    row = trial_row(spec, 1, None, score_trial(spec, obs), obs, 0.2)
    edits = row["edit_observations"]
    assert isinstance(edits, list) and edits[0]["precondition"] == "step_not_run"
    assert edits[0]["immediate"] == "unknown" and edits[0]["retained"] is None


def test_hotel_drift_fails_even_when_the_category_was_correct() -> None:
    after = itinerary("aquarium")
    assert after.draft
    content = after.draft.content.model_copy(update={"hotel_evidence_id": uuid4()})
    drift = replace(after, draft=after.draft.model_copy(update={"content": content}))
    result = observe(itinerary(), drift, after)
    assert result["immediate"] == "fail" and result["immediate_reason"] == "scope_changed"


def test_missing_or_ambiguous_target_and_allowed_dinner_insertion_are_distinct() -> None:
    after = itinerary("aquarium")
    missing = observe(itinerary("train_station"), after, after)
    assert missing["target_count"] == 0 and missing["precondition"] == "missing_target"
    ambiguous = observe(itinerary(hours=(5, 7)), after, after)
    assert ambiguous["target_count"] == 2 and ambiguous["precondition"] == "ambiguous_target"
    absent = observe(Snapshot(REQUEST), after, after)
    assert absent["target_count"] is None and absent["precondition"] == "missing_draft"
    unknown = observe(replace(itinerary(), places={}), after, after)
    assert unknown["precondition"] == "missing_place_evidence"
    add = observe(itinerary(), after, after, part="evening", goal="ramen_dinner", edit_action="add")
    assert add["target_count"] == 0 and add["precondition"] == "empty_slot"


def test_resume_blocks_mixing_old_and_new_edit_interactions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = case(user_script=[{"say": EDIT}], hard_checks=[CHECK])
    cases = tmp_path / "cases.jsonl"
    cases.write_text(spec.model_dump_json(by_alias=True), encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    original = json.dumps({"scoring_version": SCORING_VERSION})
    manifest.write_text(original, encoding="utf-8")
    assert main(["--cases", str(cases), "--resume", str(tmp_path)]) == 2
    assert "局改交互" in capsys.readouterr().out
    assert manifest.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("legacy", ["manifest", "row", "score"])
def test_non_edit_resume_force_cannot_mix_protocols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: str
) -> None:
    from eval.v3.edit_observation import INTERACTION_VERSION

    spec = case(user_script=[{"say": "这次想按标准节奏。"}])
    cases = tmp_path / "cases.jsonl"
    cases.write_text(spec.model_dump_json(by_alias=True), encoding="utf-8")
    manifest = {"interaction_version": INTERACTION_VERSION, "scoring_version": SCORING_VERSION}
    row = dict(manifest, case_id=spec.case_id, trial=1)
    if legacy == "manifest":
        del manifest["interaction_version"]
    elif legacy == "row":
        del row["interaction_version"]
    else:
        row["scoring_version"] = "old"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    trials = tmp_path / "trials.jsonl"
    original = json.dumps(row) + "\n"
    trials.write_text(original, encoding="utf-8")
    monkeypatch.setattr(
        "scripts.dev.configure_environment", lambda: pytest.fail("异版试次不能续跑")
    )
    assert main(["--cases", str(cases), "--resume", str(tmp_path), "--resume-force"]) == 2
    assert trials.read_text(encoding="utf-8") == original
