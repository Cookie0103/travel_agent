"""十四天逐日验收需要跨回合的检索证据和当前草稿展示。"""

from typing import Any

import pytest

from eval.evolve.long_coverage import inspect_days


def journey() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    items = [
        dict(start=f"2027-02-{i:02d}T02:00:00+00:00", place_evidence_id=str(i))
        for i in range(8, 22)
    ]
    row: dict[str, Any] = dict(
        request=dict(
            revision=3,
            city="京都",
            start_date="2027-02-08",
            end_date="2027-02-21",
            adults=2,
            rooms=1,
            segments=[
                dict(
                    city="京都",
                    arrive="2027-02-08",
                    depart="2027-02-14",
                    hotel_search_location="京都站",
                ),
                dict(
                    city="大阪",
                    arrive="2027-02-14",
                    depart="2027-02-21",
                    hotel_search_location="大阪站",
                ),
            ],
        ),
        draft=dict(
            draft_id="new",
            request_revision=3,
            validation=dict(status="partial"),
            content=dict(items=items),
        ),
        place_refs={
            str(i): dict(entity=f"spot-{i}", city="京都" if i < 14 else "大阪", source="local")
            for i in range(8, 22)
        },
        run="now",
        status="completed",
        error=None,
    )
    return row, [
        dict(
            kind="tool_finished",
            context=dict(run_id="now"),
            tool_name="search_places",
            code=None,
            evidence_ids=list(row["place_refs"]),
        ),
        dict(
            kind="presentation",
            tool_name="present_travel_result",
            context=dict(run_id="now"),
            presentation=dict(data=dict(draft_id="new")),
        ),
    ]


@pytest.mark.parametrize(
    "issue",
    [
        "duplicate",
        "wrong_city",
        "old_draft",
        "wrong_run",
        "failed_lookup",
        "invalid",
        "old_revision",
        "date_shift",
    ],
)
def test_span_needs_fourteen_distinct_days_with_retrieved_places(issue: str) -> None:
    r, e = journey()
    assert inspect_days([r], e)["full_span"]
    if issue == "duplicate":
        r["place_refs"]["10"]["entity"] = "spot-9"
    elif issue == "wrong_city":
        r["place_refs"]["21"]["city"] = "京都"
    elif issue == "old_draft":
        e[1]["presentation"]["data"]["draft_id"] = "old"
    elif issue == "wrong_run":
        e[1]["context"]["run_id"] = "old"
    elif issue == "failed_lookup":
        e[0]["code"] = "blocked"
    elif issue == "invalid":
        r["draft"]["validation"]["status"] = "blocked"
    elif issue == "old_revision":
        r["draft"]["request_revision"] = 1
    else:
        r["draft"]["content"]["items"][-1]["start"] = "2027-02-21T18:30:00+00:00"
    assert not inspect_days([r], e)["full_span"]


def test_city_variants_use_the_itinerary_validator() -> None:
    r, e = journey()
    r["place_refs"]["20"]["city"] = "大阪市"
    assert inspect_days([r], e)["full_span"]


@pytest.mark.parametrize("later", ["hotel", "search", "picked", "late_supplier"])
def test_skipping_does_not_authorize_more_hotel_work(later: str) -> None:
    from eval.evolve.long_coverage import lodging

    start: dict[str, Any] = dict(searches=[], picks={}, draft=None, api={}, clicked=False)
    second = dict(
        start,
        searches=["2027-02-14"],
        preview=["2027-02-20"],
        tools=[["search_hotel_offers", None, None, "live", 0, True]],
        api=dict(rakuten=1),
    )
    last = dict(start, clicked=True)
    rows = [start, second, last]
    assert lodging(rows)["scoped_live"]
    assert lodging(rows)["unselected"]
    if later == "hotel":
        last["draft"] = dict(content=dict(hotel_stays=[dict(hotel_evidence_id="hotel")]))
    if later == "search":
        last["searches"] = ["2027-02-14"]
    if later == "picked":
        last["picks"] = {"2027-02-14": "hotel"}
    if later == "late_supplier":
        last["api"] = dict(rakuten=1)
    assert not (lodging(rows)["scoped_live"] and lodging(rows)["unselected"])


def test_evidence_must_come_from_an_observed_run() -> None:
    r, e = journey()
    e[0]["context"]["run_id"] = "earlier"
    assert not inspect_days([r], e)["full_span"]
    assert inspect_days([{"run": "earlier"}, r], e)["full_span"]


def test_missing_and_inconsistent_coverage_fail_closed() -> None:
    from eval.evolve.long_coverage import check_coverage

    r, e = journey()
    with pytest.raises(ValueError):
        check_coverage({})
    invalid = dict(inspect_days([r], e), correct_dates=False)
    with pytest.raises(ValueError):
        check_coverage(dict(coverage=invalid, lodging={}))
