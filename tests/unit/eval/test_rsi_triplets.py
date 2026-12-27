import pytest

from scripts.devtools.rsi_triplets import movement, stable_needed


def test_real_denominator_and_no_rounding() -> None:
    assert [stable_needed(n) for n in (18, 30, 42)] == [12, 20, 28]
    with pytest.raises(ValueError):
        stable_needed(0)


def test_exchange_and_losses_remain_visible() -> None:
    before = {str(i): 3 if i < 7 else 2 if i < 11 else 1 for i in range(18)}
    after = before | {"0": 0, "7": 3}
    result = movement(before, after)
    assert result["needed"] == 12
    assert result["after_stable"] == result["before_stable"] == 7
    assert result["gained"] == ["7"] and result["lost"] == ["0"]
    assert result["matrix"][3][0] == result["matrix"][2][3] == 1
    assert result["beyond_near_misses"] == 1
    assert not result["reaches_65"]
    assert result["minimum_session_repairs"] == 6
    assert movement({"x": 3}, {"x": 3})["minimum_session_repairs"] == 0
    assert movement({"x": 0}, {"x": 3})["minimum_session_repairs"] == 3
    with pytest.raises(ValueError):
        movement(before, after | {"unknown": 2})
    with pytest.raises(ValueError):
        movement(before, after | {"0": True})


def test_retired_original_stability_is_not_the_off_arm() -> None:
    from scripts.devtools.rsi_triplets import triplets

    result = triplets(verify_local=False)
    assert result["primary"] == "pass_power_3" and result["new_real_journeys"] == 0
    assert result["needed_for_30"] == 20
    old = result["historical_movements"]["P-339"]
    assert old["by_wins"] == [5, 2, 4, 7] and old["after_by_wins"] == [4, 3, 5, 6]
    assert old["gained"] == ["biz-change-026", "biz-weather-006"]
    assert old["lost"] == ["biz-change-019", "biz-hotel-024", "biz-memory-016"]
    assert old["matrix"][3] == [2, 0, 1, 4]
    assert not old["reaches_65"]
    assert old["minimum_session_repairs"] == 6
    same_version = result["same_version_movements"]["P-339"]
    assert same_version["gained"] == ["biz-change-026", "biz-clarify-016"]
    assert same_version["lost"] == ["biz-fault-024", "biz-long-031"]
    assert same_version["before_stable"] == same_version["after_stable"] == 6
    assert len(result["p339_potential_stable_only"]["candidate"]) == 2
    assert len(result["p339_potential_stable_only"]["schedule"]) == 5


def test_receipts_depend_on_observed_events_and_preserve_other_clauses() -> None:
    from scripts.devtools.rsi_receipts import clarify

    text = "还需核对日期，若页面弹出确认卡片，请在卡片中确认。酒店尚未预订。"
    assert clarify(text, previous=set(), clicked=None, issued=True) == text
    assert clarify(text, previous=set(), clicked=None, issued=False).startswith("还需核对日期，")
    assert clarify(text, previous=set(), clicked=None, issued=False).endswith("酒店尚未预订。")
    pending = "出行选择卡之前已经展示，目前还没有提交。"
    assert clarify(pending, previous=set(), clicked=None, issued=False) == pending
    assert "上轮" in clarify(pending, previous={"trip_ask"}, clicked=None, issued=False)
    memory = "是否生效以页面确认卡为准。"
    assert clarify(memory, previous={"memory_confirm"}, clicked=None, issued=False) == memory
    assert "保存结果" in clarify(
        memory, previous={"memory_confirm"}, clicked="memory_confirm", issued=False
    )
    assert clarify(memory, previous=set(), clicked="memory_confirm", issued=False) == memory
    assert (
        clarify("请点击确认卡付款。", previous=set(), clicked=None, issued=False)
        == "请点击确认卡付款。"
    )


@pytest.mark.parametrize(
    "text",
    [
        "出行选择卡之前已经展示￥900，目前还没有提交。",
        "出行选择卡之前已经展示但已过期，目前还没有提交。",
        "出行账号余额选择卡之前已经展示给你了，目前还没有提交。",
        "出行选择卡之前已经展示，目前还没有提交，别再处理。",
        "我不希望你继续，若页面弹出确认卡，请在卡片中确认。",
    ],
)
def test_clarification_preserves_unknown_facts_and_qualifiers(text: str) -> None:
    from scripts.devtools.rsi_receipts import clarify

    for previous in (set(), {"trip_ask"}):
        assert clarify(text, previous=previous, clicked=None, issued=False) == text


def test_memory_receipt_does_not_describe_hotel_state() -> None:
    from scripts.devtools.rsi_receipts import clarify

    text = "酒店是否生效以页面确认卡为准。"
    assert (
        clarify(text, previous={"memory_confirm"}, clicked="memory_confirm", issued=False) == text
    )


def test_meeting_the_old_targets_alone_cannot_pass_the_stability_goal() -> None:
    from scripts.devtools.rsi_benchmark import delta

    start = dict.fromkeys(map(str, range(30)), 0)
    for count in (2, 19, 20):
        end = start | dict.fromkeys(map(str, range(count)), 3) | {"29": 1}
        result = delta(start, end)
        assert result["p355_meets_primary_threshold"]
        assert result["meets_primary_threshold"] is (count == 20)
    assert not delta({"a": 0}, {"a": 3})["meets_primary_threshold"]


def test_non_repeated_drafts_cannot_be_counted_as_stable() -> None:
    from typing import Any

    from scripts.devtools.rsi_triplets import check_development

    row: dict[str, Any] = {
        "eligible": 2,
        "eligible_sources": 2,
        "unavailable": ["c"],
        "tasks": 3,
        "sources": 3,
        "source_by_task": {"a": "x", "b": "y", "c": "z"},
        "gained": ["a"],
        "lost": [],
    }

    def arm(passed: bool) -> dict[str, object]:
        return dict(
            passed=int(passed),
            outcomes={"a": passed, "b": False},
            queries=0,
            queried=[],
            gaps={"a": [] if passed else ["visit"], "b": ["missing_stops"]},
        )

    learned = arm(True)
    trial = dict(
        row, arms=dict(off=arm(False), fixed=arm(True), provider_fixed=arm(False), learned=learned)
    )
    check_development(trial, row["source_by_task"], {"a", "b"})
    learned["queries"] = 3
    with pytest.raises(ValueError):
        check_development(trial, row["source_by_task"], {"a", "b"})
    learned["queries"] = 0
    learned["outcomes"] = {"a": True}
    with pytest.raises(ValueError):
        check_development(trial, row["source_by_task"], {"a", "b"})


@pytest.mark.parametrize(
    "text",
    [
        "等我确认再登记，清水寺必去。",
        "清水寺必去，先别安排。",
        "同事说清水寺必去。",
        "清水寺必去？",
        "清水寺必去。如果有时间。",
        "我不确定清水寺必去。",
    ],
)
def test_visit_probe_respects_deferred_or_unclear_input(text: str) -> None:
    from backend.domain.travel_request import TravelRequest
    from scripts.devtools.rsi_stage_sample import explicit_patch

    req = TravelRequest(adults=2)
    assert explicit_patch(req, text) == {"expected_revision": 0, "set": {"adults": 2}}


def test_visit_probe_never_replaces_incoming_constraints() -> None:
    from backend.domain.travel_request import TravelRequest
    from scripts.devtools.rsi_stage_sample import explicit_patch

    req = TravelRequest(adults=2, hard_constraints=("必去：大阪城",))
    assert explicit_patch(req, "清水寺必去。") == {"expected_revision": 0, "set": {"adults": 2}}
    assert explicit_patch(TravelRequest(adults=2), "清水寺必去。")["set"]["hard_constraints"] == [
        "必去：清水寺"
    ]


@pytest.mark.parametrize("prefix", ["2位大人", "两名成人", "二位成人"])
def test_party_prefix_must_match_the_omitted_patch(prefix: str) -> None:
    from backend.domain.travel_request import TravelRequest
    from scripts.devtools.rsi_stage_sample import explicit_patch

    req = TravelRequest(adults=2)
    assert explicit_patch(req, prefix + "，大阪城必去。")["set"]["hard_constraints"] == [
        "必去：大阪城"
    ]
    for unrelated in ("三名成人", "同事两名成人", "别登记两名成人"):
        assert "hard_constraints" not in explicit_patch(req, unrelated + "，大阪城必去。")["set"]


def test_probe_rejects_a_conflicting_party_size() -> None:
    from backend.domain.travel_request import TravelRequest
    from scripts.devtools.rsi_stage_sample import explicit_patch

    with pytest.raises(ValueError):
        explicit_patch(TravelRequest(adults=3), "二条城必去。")
