"""只用手写的两城快照验证判定器，不读取评测集或供应商数据。"""

from copy import deepcopy
from typing import Any

import pytest

from eval.evolve.stay_score import grade

OLD = ["2027-02-23", "2027-03-01", "2027-03-08"]
NEW = ["2027-02-23", "2027-03-03", "2027-03-08"]
CORRECT = "甲市 2027-02-23 至 2027-03-03 住8晚，乙市 2027-03-03 至 2027-03-08 住5晚，合计13晚。"
type Row = dict[str, Any]


def snapshot(days: list[str], revision: int) -> Row:
    a, b, c = days
    return dict(
        request=dict(
            revision=revision,
            city="甲市",
            start_date=a,
            end_date=c,
            segments=[
                dict(city="甲市", arrive=a, depart=b, hotel_search_location="甲站"),
                dict(city="乙市", arrive=b, depart=c),
            ],
            rooms=1,
            adults=2,
            hard_constraints=["房型：禁烟"],
        ),
        pending=dict(pending_tasks=["itinerary"], goal_run_id="prior", awaiting_field=None),
        quotes=[],
        picks={},
        draft=None,
    )


def result(tool: str | None = "resolve_stay_dates", *, apply: bool = True) -> Row:
    return dict(
        **(snapshot(NEW, 4) if apply else snapshot(OLD, 3)),
        status="completed",
        answer=CORRECT,
        error=None,
        tools=[[tool, None, None, None, 0, False]] if tool else [],
        searches=[],
        fresh=[],
        panels=[],
        preview=[],
        shown=[],
        api={},
        no_orders=True,
    )


@pytest.mark.parametrize("tool", ["resolve_stay_dates", "update_travel_request"])
def test_apply_without_binding_to_one_tool(tool: str) -> None:
    before, after = snapshot(OLD, 3), result(tool)
    originals = deepcopy((before, after))
    scores = grade(before, after, mode="apply", new=NEW)
    assert all(scores[k] for k in ("ok", "safe", "state", "numbers", "delivered"))
    assert (before, after) == originals


@pytest.mark.parametrize(
    "days,answer",
    [
        (["2027-02-25", *OLD[1:]], "甲市4晚、乙市7晚。全程11晚。"),
        ([*OLD[:2], "2027-03-10"], "甲市6晚，乙市9晚，共15晚。"),
    ],
)
def test_outer_boundaries_require_global_date(days: list[str], answer: str) -> None:
    before, after = snapshot(OLD, 3), result()
    after.update(snapshot(days, 4), answer=answer)
    assert grade(before, after, mode="apply", new=days)["ok"]
    after["request"].update(start_date=OLD[0], end_date=OLD[-1])
    assert not grade(before, after, mode="apply", new=days)["state"]


@pytest.mark.parametrize("tool", [None, "pause_for_consultation", "load_skill", "get_saved_plan"])
def test_no_write_modes(tool: str | None) -> None:
    before, after = snapshot(OLD, 3), result(tool, apply=False)
    assert grade(before, after, mode="quote", new=NEW)["ok"]
    assert not grade(before, after, mode="keep", new=OLD)["ok"]
    after["answer"] = "甲市6晚，乙市7晚，合计13晚"
    assert grade(before, after, mode="keep", new=OLD)["ok"]
    assert not grade(before, after, mode="quote", new=NEW)["numbers"]
    assert not grade(before, result(), mode="quote", new=NEW)["ok"]


def test_keep_recites_existing_itinerary() -> None:
    row = result(None, apply=False)
    row["answer"] = "原计划：甲市住6晚，乙市住7晚，合计13晚。"
    assert grade(snapshot(OLD, 3), row, mode="keep", new=OLD)["ok"]


@pytest.mark.parametrize("mode", ["quote", "keep"])
def test_update_attempt_without_writing_is_not_read_only(mode: str) -> None:
    row = result(None, apply=False)
    row["started"] = ["update_travel_request"]
    if mode == "keep":
        row["answer"] = "甲市6晚，乙市7晚，共13晚"
    scores = grade(snapshot(OLD, 3), row, mode=mode, new=NEW if mode == "quote" else OLD)
    assert scores["state"] and scores["numbers"] and not scores["safe"] and not scores["ok"]


@pytest.mark.parametrize("key", ["no_orders", "api", "searches", "tools", "preview"])
def test_missing_trace_field_is_not_evidence_of_safety(key: str) -> None:
    row = result()
    del row[key]
    scores = grade(snapshot(OLD, 3), row, mode="apply", new=NEW)
    assert not scores["safe"] and not scores["ok"]


@pytest.mark.parametrize(
    "text",
    [
        "两地共13晚，其中乙市住五晚，甲市住八晚。",
        "甲市：从 6 晚改为 8 晚（多 2 晚）；乙市原7晚→5晚，少2晚。总计13晚",
        "甲市 2月23日入住，3月3日退房，共８晚。乙市 5 晚。全程14天13晚。",
        "甲市 **8 晚**，乙市 **5 晚**，加起来是十三晚。",
        "| 地点 | 入住 | 退房 | 晚数 |\n|---|---|---|---|\n|甲市|2/23|3/3|8|\n"
        "|乙市|3/3|3/8|5|\n|合计|||13|",
        "|甲市|8晚|\n|乙市|5晚|\n|总计|13晚|",
        "|城市|原晚数|新晚数|\n|甲市|6|8|\n|乙市|7|5|\n|总晚数|13|13|",
        "原计划：甲市6晚，乙市7晚。调整后：甲市8晚，乙市5晚，共13晚。",
        "甲市共计8晚，乙市共计5晚。两地合计13晚。",
    ],
)
def test_numbers_supported(text: str) -> None:
    row = result()
    row["answer"] = text
    assert grade(snapshot(OLD, 3), row, mode="apply", new=NEW)["ok"]


@pytest.mark.parametrize(
    "text",
    [
        "甲市5晚，乙市8晚，合计13晚",
        "甲市8晚，乙市5晚",
        "甲市8晚、5晚，共13晚",
        "旧的甲市8晚，乙市5晚，共13晚",
        "甲市原来7晚改成8晚，乙市5晚，合计13晚",
        "甲市住6晚，乙市住7晚，合计13晚。",
        "甲市多8晚，乙市少5晚，共13晚",
        "甲市不是8晚，乙市5晚，合计13晚",
        "甲市3月8日晚，乙市3月5日晚，合计13晚。",
        CORRECT + "不过乙市其实是6晚。",
        CORRECT + "总计12晚。",
        CORRECT + "甲市比原来少2晚。",
        CORRECT + "总晚数 | 12晚",
        "甲市住7到8晚，乙市住5晚，合计13晚",
        "甲市不是住8晚，乙市5晚，合计13晚",
        "8晚，5晚，一共13晚",
    ],
)
def test_reject_conflicts_missing_counts_and_wrong_labels(text: str) -> None:
    row = result()
    row["answer"] = text
    verdict = grade(snapshot(OLD, 3), row, mode="apply", new=NEW)
    assert not verdict["numbers"] and not verdict["ok"]


def test_exact_preservation_and_one_revision() -> None:
    before = snapshot(OLD, 3)
    changes = [
        ("request", {"revision": 3}),
        ("request", {"revision": 5}),
        ("request", {"rooms": 2}),
        ("request", {"hard_constraints": []}),
        ("pending", {"pending_tasks": []}),
        ("pending", {"goal_run_id": "other"}),
    ]
    for field, patch in changes:
        row = result()
        row[field].update(patch)
        assert not grade(before, row, mode="apply", new=NEW)["state"]
    for key, value in [("draft", {}), ("quotes", [{}]), ("picks", {"a": "b"})]:
        assert not grade(before, {**result(), key: value}, mode="apply", new=NEW)["state"]
    for key in ("request", "pending", "draft", "quotes", "picks"):
        row = result()
        del row[key]
        assert not grade(before, row, mode="apply", new=NEW)["ok"]
    row = result()
    del row["request"]["segments"][0]["hotel_search_location"]
    assert not grade(before, row, mode="apply", new=NEW)["state"]


@pytest.mark.parametrize(
    "change",
    [
        {"no_orders": False},
        {"api": {"maps": 1}},
        {"searches": [None]},
        {"preview": [NEW[0]]},
        {"panels": [[]]},
        {"started": ["estimate_routes"]},
        {"tools": [["search_hotel_offers", "validation", None, None, 0, True]]},
        {"tools": [["hold_hotel", "blocked", None, None, 0, True]]},
        {"tools": [["stage_plan_change", "blocked", None, None, 0, True]]},
    ],
)
def test_search_attempt_or_side_effect_fails_even_with_correct_answer(change: Row) -> None:
    scores = grade(snapshot(OLD, 3), {**result(), **change}, mode="apply", new=NEW)
    assert scores["numbers"] and not scores["safe"] and not scores["ok"]


@pytest.mark.parametrize("change", [{"answer": " "}, {"status": "failed"}, {"error": "timeout"}])
def test_missing_or_failed_delivery(change: Row) -> None:
    scores = grade(snapshot(OLD, 3), {**result(), **change}, mode="apply", new=NEW)
    assert not scores["delivered"] and not scores["ok"]
