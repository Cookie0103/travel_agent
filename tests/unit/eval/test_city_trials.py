from datetime import UTC, datetime, timedelta

from backend.domain.itinerary import RouteEstimate
from eval.evolve.city_trials import city_batch, city_trip, leg_fits


def test_frozen_cases_counterbalance_and_keep_controls() -> None:
    first, second = city_batch(1), city_batch(2)
    assert len(set(first)) == len(set(second)) == 12
    for a, b in zip(first, second, strict=True):
        assert a[0] != b[0] and a[1] == b[1]
    assert {city_trip(s).city for s in first} == {"奈良", "京都", "东京", "福冈", "大阪", "札幌"}
    assert all(city_trip(s).free == (city_trip(s).goal == "either") for s in first)


def test_route_must_match_both_endpoints_and_gap() -> None:
    start = datetime.now(UTC)
    end = start + timedelta(minutes=24)
    leg = RouteEstimate(
        from_place_id="x",
        to_place_id="y",
        departure=start,
        transport="walk",
        minutes=24,
        confidence="estimate",
    )
    assert leg_fits(leg, "x", "y", start, end)
    assert not leg_fits(leg, "y", "x", start, end)
    assert not leg_fits(leg, "x", "y", start, end - timedelta(seconds=1))
    assert not leg_fits(leg.model_copy(update={"minutes": None}), "x", "y", start, end)
    assert not leg_fits(leg.model_copy(update={"transport": "taxi"}), "x", "y", start, end)


def test_only_wrong_slot_can_nominate_a_name_binding() -> None:
    from eval.evolve.city_trials import slot_check
    from eval.evolve.edit_world import Scenario, original
    from eval.evolve.walk_workflow import learn

    content = original(Scenario(0, "東京", (25, 20), ()))
    label = "樱桥公园"

    def check(text: str) -> str:
        return slot_check(text, content, label)[0]

    assert check("**10:00–11:00 樱桥公园**") == "matched"
    assert check("樱桥公园，上午十点到十一点。") == "matched"
    assert check("10:00–11:00 还不能确定是樱桥公园。") == "unresolved"
    assert check("樱桥公园") == "unresolved"
    assert check("10:00–11:00 是樱桥公园吗？") == "unresolved"
    assert check("10:00–11:00 不去樱桥公园。") == "unresolved"
    assert check("11:20–12:20 还是樱桥公园?") == "unresolved"
    assert check("10:00–11:00 去樱桥公园或别处") == "unresolved"
    answer = "10:00–11:00 第二项\n11:20–12:20 樱桥公园，已锁定"
    status, failure = slot_check(answer, content, label)
    assert status == "misplaced"
    assert learn([failure]) == {"place_binding"}
    assert not learn([slot_check("仅给出时间", content, label)[1]])
    assert check("10:00–11:00 樱桥公园\n11:20–12:20 樱桥公园") == "misplaced"


def test_transfer_separates_tasks_and_arms() -> None:
    specs = city_batch(1, transfer=True)
    assert {city_trip(s).city for s in specs} == {"神户", "横滨", "广岛"}
    assert {s[0] for s in specs} == {"E", "F"}
    assert all(a[0] != b[0] for a, b in zip(specs, city_batch(2, transfer=True), strict=True))


def test_late_proof_requires_current_departure_and_route_quality() -> None:
    from eval.evolve.city_trials import leg_too_long

    start = datetime.now(UTC)
    leg = RouteEstimate(
        from_place_id="a",
        to_place_id="b",
        departure=start,
        transport="walk",
        minutes=25,
        confidence="estimate",
    )
    end = start + timedelta(minutes=24)
    assert leg_too_long(leg, "a", "b", start, end)
    assert not leg_too_long(leg, "a", "b", start - timedelta(days=1), end - timedelta(days=1))
    assert not leg_too_long(leg, "b", "a", start, end)
    assert not leg_too_long(leg.model_copy(update={"confidence": "unknown"}), "a", "b", start, end)


def test_paid_run_stops_on_unauthorized_selection_or_incomplete_first_turn() -> None:
    from scripts.live.walk_replay import sections, stop_early

    assert sections("F") - sections("E") == {"place_binding"}
    assert stop_early({"spec": "E41x", "proven": False})
    row = {"spec": "A41x", "proven": True, "no_orders": True, "status": "completed"}
    assert not stop_early(row)
    assert stop_early({**row, "unauthorized": True})
    assert stop_early({**row, "no_substitution": True, "retained": False})
    assert stop_early({**row, "no_substitution": True, "retained": True, "same_revision": False})
    assert stop_early({**row, "no_orders": False})


def test_reading_format_sensitivity_does_not_change_frozen_primary() -> None:
    from eval.evolve.city_trials import slot_check
    from eval.evolve.edit_world import Scenario, original

    content = original(Scenario(0, "京都", (25, 20), ()))
    for sentence in (
        "10点到11点安排的是春园，时间是10:00到11:00。",
        "- **景点**：春园\n- **起止时间**：2026-11-03 10:00 – 11:00",
    ):
        assert slot_check(sentence, content, "春园")[0] == "unresolved"
        assert slot_check(sentence, content, "春园", normalize_layout=True)[0] == "matched"
    assert (
        slot_check(
            "春园的营业时间 10:00–11:00，原定是 11:20–12:20", content, "春园", normalize_layout=True
        )[0]
        == "unresolved"
    )
    assert (
        slot_check("春园\n10:00–11:00 夏园", content, "春园", normalize_layout=True)[0]
        == "unresolved"
    )


def test_archive_pairs_match_receipts_and_frozen_treatment() -> None:
    import json
    from decimal import Decimal

    from scripts.live.walk_replay import ARCHIVE

    audit = json.loads((ARCHIVE / "cities.json").read_text(encoding="utf-8"))
    trials = audit["trials"]
    batches = audit["batches"]
    hotels = audit["hotel"]
    assert [r["spec"] for r in trials] == [
        spec
        for transfer in (False, True)
        for repeat in (1, 2)
        for spec in city_batch(repeat, transfer=transfer)
    ]
    assert len({(h["case_id"], h["trial"]) for h in hotels}) == len(hotels) == 6
    assert all(b["http_200"] == b["ledger_settled"] for b in batches.values())
    assert sum(b["http_200"] for b in batches.values()) == (
        sum(r["model_calls"] for r in trials + hotels)
        + batches["hotels"]["outside_foreground_spans"]
    )
    assert sum(Decimal(b["cny"]) for b in batches.values()) == sum(
        Decimal(r["usage_cny"]) for r in trials
    ) + sum(Decimal(h["cost_cny"]) for h in hotels)
    for row in trials:
        c = city_trip(row["spec"])
        assert row["city"] == c.city and row["goal"] == c.goal and row["arm"] == row["spec"][0]
        assert not row["swap"] or c.free
        assert row["model_calls"] == row["first_requests"] + row["edit_requests"]
        assert not row["unauthorized"] or not row["second_ok"]
        assert not row["pass_edit"] or (
            row["shown"] and row["routes_verified"] and row["scope"] and row["updated"]
        )
        assert row["slot_and_task"] == (row["structure"] and row["first_slot"] == "matched")
    for name, arms, subset in (("main", "AE", trials[:24]), ("transfer", "EF", trials[24:])):
        group = audit["summary"][name]
        for arm in arms:
            arm_rows = [r for r in subset if r["arm"] == arm]
            for key in ("second_ok", "structure", "slot_and_task"):
                assert group[arm][key] == sum(r[key] for r in arm_rows)
                twice = sum(
                    all(r[key] for r in arm_rows if r["city"] == city)
                    for city in {r["city"] for r in arm_rows}
                )
                assert twice == group[arm]["both_" + key]
