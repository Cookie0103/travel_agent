"""世界供给检查复用实际报价，然后独立验证三列输出边界。"""

import asyncio
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from backend.adapters.evaluation_faults import evaluation_inventory
from backend.domain.travel_request import TravelRequest
from eval.core.evaluation_world import phase2_world
from eval.v3.cases import V3Case
from eval.v3.feasibility import Finding, check_cases, quote

ROOT = Path(__file__).resolve().parents[3]
SEED = {
    "city": "京都",
    "start_date": "2026-11-10",
    "end_date": "2026-11-11",
    "adults": 2,
    "child_ages": [],
    "rooms": 1,
}


def scenario(
    case_id: str,
    checks: list[dict[str, object]],
    *,
    request: dict[str, object] | None = None,
    steps: list[dict[str, object]] | None = None,
) -> V3Case:
    return V3Case.model_validate(
        {
            "case_id": case_id,
            "category": "commerce",
            "title": "静态供给夹具",
            "setup": {"request": {**SEED, **(request or {})}},
            "user_script": steps or [{"say": "比较住宿"}],
            "hard_checks": checks,
            "rubric": [{"id": f"r{i}", "q": "q"} for i in range(3)],
        }
    )


def run(cases: Sequence[V3Case]) -> list[Finding]:
    return asyncio.run(check_cases(cases))


def test_static_supply_includes_hotels_beyond_the_product_sample() -> None:
    async def survey() -> None:
        world = phase2_world()
        city = next(c for c in world.cities if c.city == "京都")
        async with evaluation_inventory(world) as provider:
            supply = await quote(
                provider, world, TravelRequest.model_validate(SEED), 0, empty=False
            )
        assert supply is not None
        assert len(city.hotels) == 16
        assert {card["hotel_id"] for card in supply.cards} == {str(h.number) for h in city.hotels}

    asyncio.run(survey())


def test_latest_display_caps_one_stay_even_when_static_supply_is_larger() -> None:
    checks: list[dict[str, object]] = [
        {
            "id": f"show-{count}",
            "type": "hotel",
            "scope": "shown",
            "turn": "latest",
            "min_offers": count,
        }
        for count in (10, 11)
    ]
    assert run([scenario("large-pool", checks)]) == [
        Finding("large-pool", "show-10", True),
        Finding("large-pool", "show-11", False),
    ]


def test_budget_uses_first_possible_tier_then_the_full_accepted_supply() -> None:
    def case(name: str, upper: int, offers: int) -> V3Case:
        return scenario(
            name,
            [
                {"id": "relax-card", "type": "card", "kind": "budget_relaxation"},
                {
                    "id": "offers",
                    "type": "hotel",
                    "scope": "shown",
                    "turn": "latest",
                    "min_offers": offers,
                    "where": {"breakfast": True},
                },
            ],
            request={
                "lodging_budget": {
                    "amount": {"upper": upper},
                    "basis": "per_room_night",
                    "currency": "JPY",
                }
            },
            steps=[
                {"say": "比较住宿"},
                {"card": {"kind": "budget_relaxation", "option": "accept"}},
            ],
        )

    # 3500 的首档 7000 只有一家，不能假定用户接受接下来的 10500。
    # 5600 的首档 8400 有四家；出卡前诊断的三家上限不限制接受后重新搜索。
    rows = run([case("narrow", 3500, 2), case("wider", 5600, 4)])
    assert rows == [
        Finding("narrow", "relax-card", True),
        Finding("narrow", "offers", False),
        Finding("wider", "relax-card", True),
        Finding("wider", "offers", True),
    ]


def test_hotel_check_uses_reachable_terminal_scope_and_real_matching() -> None:
    known = scenario(
        "reached",
        [
            {
                "id": "end",
                "type": "request_field",
                "field": "end_date",
                "op": "equals",
                "value": "2026-11-11",
            },
            {
                "id": "within",
                "type": "hotel",
                "scope": "shown",
                "turn": "latest",
                "min_offers": 4,
                "first_n_match": 4,
                "where": {"max_station_m": 500},
            },
            {
                "id": "too-many",
                "type": "hotel",
                "scope": "shown",
                "turn": "latest",
                "min_offers": 5,
                "first_n_match": 5,
                "where": {"max_station_m": 500, "min_rating": 5},
            },
        ],
        request={"end_date": None},
        steps=[{"say": "请把退房日期定为11月11日", "when": ["dates_unset"]}],
    )
    unknown = scenario(
        "unknown",
        [{"id": "terminal", "type": "hotel", "scope": "selected", "where": {"breakfast": True}}],
        request={"end_date": None},
    )
    assert run([known, unknown]) == [
        Finding("reached", "within", True),
        Finding("reached", "too-many", False),
    ]


def test_must_visit_uses_catalog_aliases_and_rain_uses_full_calendar_window() -> None:
    def case(name: str, place: str, end: str) -> V3Case:
        return scenario(
            name,
            [
                {"id": "visit", "type": "validator", "code": "must_visit"},
                {"id": "rain", "type": "validator", "code": "rain_plan"},
            ],
            request={
                "start_date": "2026-11-12",
                "end_date": end,
                "hard_constraints": (f"必去：{place}",),
            },
        )

    assert run(
        [case("known", "桂离宫", "2026-11-12"), case("missing", "未知地点", "2026-11-13")]
    ) == [
        Finding("known", "visit", True),
        Finding("known", "rain", True),
        Finding("missing", "visit", False),
        Finding("missing", "rain", False),
    ]


def test_cli_outputs_only_ids_and_verdict_or_sanitized_error(tmp_path: Path) -> None:
    outside = tmp_path / "-private name with spaces.jsonl"
    case = scenario(
        "case-id",
        [{"id": "visit-id", "type": "validator", "code": "must_visit"}],
        request={"hard_constraints": ("必去：桂离宫",)},
    )
    outside.write_text(case.model_dump_json() + "\n", encoding="utf-8")
    command = [
        sys.executable,
        str(ROOT / "scripts/dev.py"),
        "eval-v3-feasibility",
        f"--cases={outside.name}",
    ]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (0, "case-id\tvisit-id\t可行\n", "")
    malformed = '{"title":"PRIVATE_BODY","case_id":"/bad/path"}'
    invalid_case_id = case.model_dump(mode="json")
    invalid_case_id["case_id"] = "unsafe\ncase"
    invalid_check_id = case.model_dump(mode="json")
    invalid_check_id["hard_checks"][0]["id"] = "unsafe\tcolumn"
    invalid = ("", malformed, json.dumps(invalid_case_id), json.dumps(invalid_check_id))
    for value in invalid:
        outside.write_text(value + "\n", encoding="utf-8")
        result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
        assert (result.returncode, result.stdout) == (2, "")
        assert "PRIVATE_BODY" not in result.stderr and "/bad/path" not in result.stderr
        assert str(outside) not in result.stderr and outside.name not in result.stderr
    extra = subprocess.run(
        [*command, "--bad", str(outside)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (extra.returncode, extra.stdout) == (2, "")
    assert str(outside) not in extra.stderr and outside.name not in extra.stderr
