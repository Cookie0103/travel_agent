import json
from pathlib import Path

import pytest

from backend.domain.draft_feedback import FeedbackFrame, feedback_facts, with_hints


def test_feedback_is_observed_from_actual_check_and_directive_only_once() -> None:
    frame = FeedbackFrame.model_validate(
        {
            "checks": [
                {
                    "subject": "day:2026-12-05",
                    "status": "unknown",
                    "code": "pace_too_sparse",
                    "message": "2026-12-05 只有1个，至少2个；请补充。",
                },
                {
                    "subject": "item:0",
                    "status": "unknown",
                    "code": "rain_plan",
                    "message": "大阪 2026-12-05 的降水概率未核实。",
                },
            ]
        }
    )
    facts = feedback_facts(frame)
    assert set(facts) == {"day_too_sparse"}
    frame = frame.model_copy(update={"below_minimum": ["12 月 5 日仅一个地点"]})
    facts = feedback_facts(frame)
    hints = {"day_below_minimum": "补足出现缺口的完整游览日。"}
    seen: set[str] = set()
    first, second = with_hints(facts, hints, seen), with_hints(facts, hints, seen)
    assert first["todos"] == second["todos"]
    assert first["hints"] == hints and "hints" not in second


def test_feedback_requires_matching_server_facts_for_each_signal() -> None:
    checks = [
        ("place:p1", "conflict", "repeated_place_warning", "大阪公园安排2次（12月5、6日）。修复。"),
        ("required_place:0", "conflict", "must_visit", "未安排已核实的寺院。"),
        (
            "item:0",
            "unknown",
            "rain_plan",
            "降水概率 85%，请换室内项目或提供同城且该时段可用的室内备选。",
        ),
        ("revision", "conflict", "edit_scope", "前一版有范围外的修改。"),
        ("required_place:1", "unknown", "must_visit", "地点不存在。"),
    ]
    frame = FeedbackFrame.model_validate(
        {
            "checks": [
                dict(zip(("subject", "status", "code", "message"), values, strict=True))
                for values in checks
            ],
            "item_labels": {"item:0": "2026-12-05 大阪公园"},
            "changes": ["2026-12-05 18:00 晚餐"],
            "missing_stays": ["大阪 12月5日至7日"],
            "original_scope": {"city": "大阪", "pace": "标准"},
            "current_scope": {"city": "京都", "pace": "慢节奏"},
            "draft_hotels": ["hotel-1"],
            "picked_hotels": ["hotel-2"],
        }
    )
    facts = feedback_facts(frame)
    assert set(facts) == {
        "repeated_place",
        "must_visit_missing",
        "rain_outdoor_no_backup",
        "edit_outside_scope",
        "hotel_unpicked_for_segment",
        "draft_stale",
    }
    assert (
        len(facts["must_visit_missing"]) == 1 and "大阪公园" in facts["rain_outdoor_no_backup"][0]
    )
    assert len(facts["draft_stale"]) == 2 and "18:00" in facts["edit_outside_scope"][0]
    assert (
        feedback_facts(
            FeedbackFrame(original_scope={"pace": "标准"}, current_scope={"pace": "慢节奏"})
        )
        == {}
    )


def test_frozen_directive_length_and_hash(tmp_path: Path) -> None:

    from backend.tools.skill_config import SkillConfig
    from eval.v3.run import freeze_candidate

    directory = tmp_path / "candidate"
    directory.mkdir()
    hints = directory / "feedback.json"
    config = SkillConfig(directory=directory)
    hints.write_text(json.dumps({"day_below_minimum": "改" * 121}))
    with pytest.raises(ValueError):
        config.versions()
    hints.write_text(json.dumps({"day_below_minimum": "改足景点"}))
    versions = config.versions()
    frozen = freeze_candidate(config, tmp_path, versions)
    hints.write_text("{}")
    assert frozen.versions() == versions and config.versions() != versions


def test_paired_target_change_tracks_regression_on_the_same_attempt() -> None:
    from eval.v3.phase3_gates import paired_target_changes

    def attempt(n: int, places: str, opening: str, *, infra: bool = False) -> dict[str, object]:
        return {
            "case_id": "synthetic-reflection",
            "trial": n,
            "infra_error": "timeout" if infra else None,
            "success": places == opening == "pass",
            "checks": [
                {"id": k, "tier": "hard", "outcome": v}
                for k, v in (("places", places), ("opening", opening))
            ],
        }

    old = [attempt(1, "fail", "pass"), attempt(2, "fail", "pass"), attempt(3, "pass", "pass")]
    new = [
        attempt(3, "fail", "pass", infra=True),
        attempt(2, "pass", "pass"),
        attempt(1, "pass", "fail"),
    ]
    assert paired_target_changes(old, new, {"places"})["places"] == {
        "pairs": {"fail_to_pass": 2, "infrastructure": 1},
        "repaired_and_trial_passed": 1,
        "new_check_failures_on_repaired_pairs": {"opening": 1},
    }
    with pytest.raises(ValueError, match="不一致"):
        paired_target_changes(old, new[:2], {"places"})
    with pytest.raises(ValueError, match="重复"):
        paired_target_changes(old + [old[0]], new, {"places"})


def test_two_gates_reject_small_target_and_regression() -> None:
    from eval.v3.phase3_gates import decide

    left = {
        "check_failures": {"target": 10},
        "passes": 60,
        "blocking": {"opening_hours": 2},
        "mean_business_jpy": 2,
        "mean_probability": 0.1,
        "skill_recall": {"hotel-comparison": {"hit": 7, "eligible": 10}},
    }
    right = {**left, "check_failures": {"target": 6}, "passes": 58}
    changes = {"one": ["target"]}
    assert decide(left, right, changes, reflection=True, lower=-0.09)["passed"]
    assert not decide(left, {**right, "passes": 57}, changes, reflection=True, lower=0)["passed"]
    assert not decide(left, left, changes, reflection=True, lower=0)["retained"]
    right = {**left, "check_failures": {"target": 5}}
    assert decide(left, right, changes, reflection=False, lower=-0.08)["passed"]
    assert not decide(left, right, changes, reflection=False, lower=-0.081)["passed"]
    assert not decide(
        left, {**right, "mean_probability": 0.09}, changes, reflection=False, lower=0
    )["passed"]
    assert not decide(
        {**left, "check_failures": {"target": 1}},
        {**right, "check_failures": {}},
        changes,
        reflection=False,
        lower=0,
    )["passed"]


def test_model_gets_frozen_instruction_and_fenced_facts_but_view_gets_neither() -> None:
    from backend.tools.contracts import ToolResult
    from backend.tools.fencing import fence_payload

    result = ToolResult(
        {"draft_id": "known"},
        draft_feedback={
            "todos": {"repeated_place": ["大阪公园重复"]},
            "hints": {"repeated_place": "替换重复地点。"},
        },
    )
    payload = fence_payload(result.payload(), "stage_plan_change")
    feedback = payload["draft_feedback"]
    assert isinstance(feedback, dict)
    assert feedback["hints"] == {"repeated_place": "替换重复地点。"}
    assert "<untrusted_text>" in feedback["todos"]["repeated_place"][0]
    assert result.payload(include_skills=False)["data"] == {"draft_id": "known"}
    assert "draft_feedback" not in result.payload(include_skills=False)


def test_stable_explicit_failures_and_signal_screening_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eval.v3 import feedback_replay

    target = tmp_path / "feedback-frames"
    target.mkdir()
    rows = []
    for i in range(21):
        row = {
            "case_id": f"rf-test-{i}",
            "trial": 1,
            "checks": [
                {
                    "id": "target",
                    "tier": "hard",
                    "outcome": "unknown" if i < 10 or i == 20 else "pass",
                },
                {"id": f"validator_opening_hours_{i}", "tier": "hard", "outcome": "fail"},
            ],
        }
        rows.append(row)
        factual = {
            "checks": [
                {
                    "subject": "required_place:0",
                    "status": "conflict",
                    "code": "must_visit",
                    "message": "缺必去地点。",
                }
            ]
        }
        # 每个试验先有带信号的种子草稿。最后的普通展示也能观察到状态，但都不是暂存。
        stage: dict[str, object] = {
            "tool": "stage_plan_change",
            "frame": factual,
            "staged": {"draft_id": "saved"},
        }
        events: list[dict[str, object]] = [{**stage, "tool": "persisted_without_stage_event"}]
        if i != 20:
            final: dict[str, object] = stage if i < 8 or i == 10 else {**stage, "frame": {}}
            events.extend([stage, final])
        events.append({"tool": "present_travel_result", "frame": factual, "staged": None})
        (target / f"rf-test-{i}-1.json").write_text(json.dumps(events))
    monkeypatch.setattr(feedback_replay, "reflection_rows", lambda directory: rows)
    report = feedback_replay.screen(tmp_path)
    assert report["failure_counts"] == {"target": 11}
    assert report["eligible"]["target"]["failures"] == 10
    assert report["eligible"]["target"]["passes"] == 10
    assert report["eligible"]["target"]["signals"]["must_visit_missing"] == {
        "failed_hits": 8,
        "passed_hits": 1,
        "accepted": True,
    }


def test_minimum_distinct_places_is_separate_from_pace_advice() -> None:
    from datetime import date, datetime
    from uuid import uuid4

    from backend.domain.draft_feedback import minimum_place_gaps
    from backend.domain.opening_hours import TOKYO
    from backend.domain.plans import PlanItem

    a, fresh_a, b = uuid4(), uuid4(), uuid4()
    identities = {a: "museum", fresh_a: "museum", b: "park"}
    # 2 日同一地点出现两次，3 日空白，4 日有两个不同地点。旅程首末日不触发。
    items = [
        PlanItem(
            place_evidence_id=place,
            start=datetime(2026, 12, day, hour, tzinfo=TOKYO),
            end=datetime(2026, 12, day, hour + 1, tzinfo=TOKYO),
        )
        for day, hour, place in [(2, 9, a), (2, 12, fresh_a), (4, 9, a), (4, 12, b)]
    ]
    assert minimum_place_gaps(date(2026, 12, 1), date(2026, 12, 5), items, identities) == [
        "2026-12-02 有 1 个不同地点，还需 1 个",
        "2026-12-03 有 0 个不同地点，还需 2 个",
    ]
    assert not minimum_place_gaps(date(2026, 12, 1), date(2026, 12, 2), items, identities)
    assert with_hints({"day_too_sparse": ["建议四个"]}, {"day_too_sparse": "旧指令"}, set()) == {
        "todos": {"day_too_sparse": ["建议四个"]}
    }
