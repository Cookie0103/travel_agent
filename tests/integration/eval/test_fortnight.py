"""同一条日本 14 日脚本验证限额与批量工具。走真实 PostgreSQL 和合成供应商。"""

from datetime import date, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from sqlalchemy import URL

from backend.adapters.evaluation_faults import evaluation_data
from backend.domain.opening_hours import opening_state
from backend.persistence.plans import latest_draft
from backend.persistence.travel import owned_request
from backend.profile import planning_limits
from backend.services.hotel_selection import skip_hotels
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.core.evaluation_world import phase2_world
from eval.v3.run import create_trial_context
from tests.integration.eval.test_eval_v3_smoke import REQUEST, in_eval_db, make

pytestmark = pytest.mark.integration


def test_four_cities_within_two_weeks(postgres_url: URL) -> None:
    first = date(2026, 11, 3)
    days = [first + timedelta(days=n) for n in range(14)]
    world = phase2_world(weather_by_date={day: "sunny" for day in days})
    segments = [
        {"city": city, "arrive": str(days[start]), "depart": str(days[end])}
        for city, start, end in (("東京", 0, 4), ("京都", 4, 7), ("奈良", 7, 10), ("大阪", 10, 13))
    ]
    case = make(
        world="phase2",
        setup={
            "request": {
                **REQUEST,
                "city": "東京",
                "end_date": str(days[-1]),
                "transport": "transit",
                "segments": segments,
            }
        },
        user_script=[{"say": "两周玩东京、京都、奈良和大阪，每天三个景点，先不选酒店。"}],
    )

    completed: list[list[tuple[str, str, str]]] = []

    async def run(business: DatabaseEvaluation, cap: int, batched: bool) -> int:
        context = await create_trial_context(business, case, world)
        db = business.sessions.database
        live = evaluation_data("phase2-world", db, business.dsn(), world)
        route_requests = 0

        async def count_routes(request: httpx.Request) -> None:
            nonlocal route_requests
            if request.url.host == "routes.googleapis.com":
                route_requests += 1

        live.http.event_hooks["request"].append(count_routes)
        travel = TravelService(db, live, today=lambda: world.today)
        executor = TravelToolExecutor(
            travel, max_calls=cap, max_validations=planning_limits(automated=True).max_validations
        )
        request = await travel.read_request(context)
        async with db.sessions.begin() as session:
            row = await owned_request(session, context)
            assert row is not None
            skip_hotels(row, request)
        assert (await travel.read_request(context)).lodging_skipped
        revision = (await travel.read_request(context)).revision
        items: list[dict[str, str]] = []
        used: set[str] = set()
        order: list[tuple[str, str, str]] = []
        try:
            for index, segment in enumerate(segments):
                pool: dict[str, tuple[str, str | None]] = {}
                city = segment["city"]
                for query in (
                    "博物馆 美术馆",
                    "庭园 公园",
                    "水族馆 动物园",
                    "观景点 购物中心",
                    "神社 寺庙",
                ):
                    found = await executor.execute(
                        context, "search_places", {"city": city, "query": query, "limit": 8}
                    )
                    if found.detail == ("tool_call_cap",):
                        assert cap == 40
                        async with db.sessions.begin() as session:
                            assert await latest_draft(session, context) is None
                        return executor.calls
                    assert found.code is None, found
                    rows = found.data["places"]
                    assert isinstance(rows, list)
                    for row in rows:
                        pool[row["place_id"]] = (row["evidence_id"], row["opening_hours"])
                for day in days:
                    if str(day) < segment["arrive"] or str(day) >= segment["depart"] and index < 3:
                        continue
                    daily = []
                    for hour in (9, 12, 15):
                        start = datetime.fromisoformat(f"{day}T{hour:02d}:00+09:00")
                        end = start + timedelta(hours=1)
                        identity, ref = next(
                            (k, r)
                            for k, (r, h) in pool.items()
                            if k not in used and opening_state(h, start, end) == "open"
                        )
                        used.add(identity)
                        order.append((identity, start.isoformat(), end.isoformat()))
                        daily.append(
                            {
                                "place_evidence_id": ref,
                                "start": start.isoformat(),
                                "end": end.isoformat(),
                            }
                        )
                    legs = [
                        {
                            "from_evidence_id": a["place_evidence_id"],
                            "to_evidence_id": b["place_evidence_id"],
                            "departure": a["end"],
                        }
                        for a, b in zip(daily, daily[1:], strict=False)
                    ]
                    refs: list[str] = []
                    for group in [legs] if batched else [[leg] for leg in legs]:
                        routes = await executor.execute(
                            context,
                            "estimate_routes",
                            {"expected_revision": revision, "legs": group},
                        )
                        if routes.detail == ("tool_call_cap",):
                            assert cap == 40
                            async with db.sessions.begin() as session:
                                assert await latest_draft(session, context) is None
                            return executor.calls
                        assert routes.code is None, routes
                        refs.extend(routes.evidence_ids)
                    for item, route in zip(daily[1:], refs, strict=True):
                        item["route_evidence_id"] = route
                    items.extend(daily)
            staged = await executor.execute(
                context,
                "stage_plan_change",
                {
                    "change": {
                        "kind": "initial",
                        "proposal": {"expected_revision": revision, "items": items},
                    }
                },
            )
            assert staged.code is None, staged
            saved = await executor.plans.get_draft(
                context.user_id, UUID(str(staged.data["draft_id"]))
            )
            cards = saved["cards"]
            assert isinstance(cards, list) and len(cards) == len(used) == 42
            assert len({item["start"][:10] for item in items}) == 14
            assert sum("route_evidence_id" in item for item in items) == route_requests == 28
            assert saved["status"] == "staged" and not saved["conditions_changed"]
            assert all(
                all(card[key] == value for key, value in item.items())
                for card, item in zip(cards, items, strict=True)
            )
            completed.append(order)
            report = staged.data["validation"]
            assert (
                isinstance(report, dict)
                and report["status"] != "conflict"
                and not staged.data.get("repairs")
            )
            return executor.calls
        finally:
            await live.close()

    async def experiment(business: DatabaseEvaluation) -> None:
        assert await run(business, 40, False) == 40
        for cap in (96, 160, 256):
            assert await run(business, cap, False) == 49
        assert await run(business, 40, True) == 35
        assert len(completed) == 4 and all(plan == completed[0] for plan in completed)

    in_eval_db(postgres_url, experiment)
