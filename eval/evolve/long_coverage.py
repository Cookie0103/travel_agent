"""跨段行程开发复验。只用当前草稿对照实际返回的地点证据及申请日期。"""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from backend.domain.execution import RunContext
from backend.domain.opening_hours import TOKYO
from backend.domain.travel_request import TravelRequest, cities_on, same_city
from backend.persistence.database import Database
from backend.persistence.travel import evidence_from_row, find_evidence
from eval.evolve.journey_metrics import EXPECTED, dates, overnight

type Row = dict[str, Any]


async def place_refs(db: Database, ctx: RunContext, row: Row) -> Row:
    draft = row["draft"]
    if not draft or draft["request_revision"] != row["request"]["revision"]:
        return {}
    request = TravelRequest.model_validate(row["request"])
    ids = [UUID(item["place_evidence_id"]) for item in draft["content"]["items"]]
    found = {}
    async with db.sessions.begin() as session:
        for raw in await find_evidence(session, ctx, ids):
            if raw.invalidated or raw.kind != "place":
                continue
            ev = evidence_from_row(raw)
            if (
                ev.status == "verified"
                and ev.data_mode in {"snapshot", "live"}
                and ev.applicable(request, datetime.now(UTC))
                and isinstance(ev.value, dict)
                and ev.entity_id == ev.value.get("place_id")
                and ev.value.get("city")
            ):
                found[str(ev.evidence_id)] = dict(
                    entity=ev.entity_id, city=ev.value["city"], source=ev.provider
                )
    return found


def inspect_days(rows: list[Row], events: list[Row]) -> Row:
    row = rows[-1]
    runs = {r["run"] for r in rows}
    # 验收目标只出现在助手运行之后。地点来源必须可由工具成功事件交叉验证。
    first, second = EXPECTED["ft-u03"]
    start, end = date.fromisoformat(first[1]), date.fromisoformat(second[2])
    target = {start + timedelta(days=i) for i in range((end - start).days + 1)}
    req = TravelRequest.model_validate(row["request"])
    draft = row["draft"] or {}
    fresh = bool(draft and draft["request_revision"] == req.revision)
    verified = {
        k
        for e in events
        if e["kind"] == "tool_finished"
        and e["context"]["run_id"] in runs
        and not e["code"]
        and e["tool_name"] in ("search_places", "get_place_facts")
        for k in e["evidence_ids"]
    }
    seen = set()
    days = set()
    invalid = duplicates = 0
    providers: Counter[str] = Counter()
    for item in draft["content"]["items"] if fresh else []:
        day = datetime.fromisoformat(item["start"]).astimezone(TOKYO).date()
        key = item["place_evidence_id"]
        place = row["place_refs"].get(key)
        if (
            day not in target
            or key not in verified
            or not place
            or not any(same_city(place["city"], name) for name in cities_on(req, day))
        ):
            invalid += 1
        elif place["entity"] in seen:
            duplicates += 1
        else:
            seen.add(place["entity"])
            days.add(day)
            providers[place["source"]] += 1
    displayed = bool(
        fresh
        and any(
            e["kind"] == "presentation"
            and e["tool_name"] == "present_travel_result"
            and e["context"]["run_id"] == row["run"]
            and (e.get("presentation") or {}).get("data", {}).get("draft_id") == draft["draft_id"]
            for e in events
        )
    )
    status = draft["validation"]["status"] if fresh else None
    changed = dates(row) == EXPECTED["ft-u03"]
    result: Row = dict(
        fresh=fresh,
        completed=row["status"] == "completed" and not row["error"],
        target=len(target),
        valid_days=len(days),
        missing_days=sorted((d - start).days + 1 for d in target - days),
        correct_dates=changed,
        invalid_items=invalid,
        repeat_items=duplicates,
        providers=dict(providers),
        unique_places=len(seen),
        shown=displayed,
        validation=status,
    )
    result["full_span"] = full_span(result)
    return result


def full_span(data: Row) -> bool:
    return bool(
        data["completed"]
        and data["fresh"]
        and data["correct_dates"]
        and data["valid_days"] == data["target"] == 14
        and not data["invalid_items"]
        and data["shown"]
        and data["validation"] in ("partial", "complete")
    )


def check_coverage(result: Row) -> None:
    from scripts.live.fortnight_report import require

    require("coverage" in result and "lodging" in result)
    data = result["coverage"]
    missing = data["missing_days"]
    require(data["target"] == 14 and data["valid_days"] == 14 - len(missing))
    require(sorted(set(missing)) == missing and set(missing) <= set(range(1, 15)))
    require(data["unique_places"] == sum(data["providers"].values()) >= data["valid_days"])
    require(data["full_span"] is full_span(data))
    hotel = result["lodging"]
    require(hotel["skipped"] == bool(result.get("continuation", {}).get("clicked")))
    require(hotel["outcome"] == result["diagnosis"]["followup"]["night_preview"])
    require(hotel["live_calls"] == result["billing"]["api_charged"].get("rakuten", 0))
    if hotel["scoped_live"]:
        require(
            not hotel["extra_searches"]
            and hotel["live_calls"] == 1
            and hotel["outcome"].removeprefix("corrected_") in ("empty", "returned")
        )


def lodging(rows: list[Row]) -> Row:
    read, update, *rest = rows
    outcome = overnight(update)
    unselected = True
    for r in rows:
        content = (r["draft"] or {}).get("content", {})
        if r["picks"] or content.get("hotel_stays") or content.get("hotel_evidence_id"):
            unselected = False
    outside = sum(len(r["searches"]) for r in (read, *rest))
    live = sum(r["api"].get("rakuten", 0) for r in rows)
    return dict(
        skipped=len(rest) == 1 and rest[0]["clicked"],
        unselected=unselected,
        extra_searches=outside,
        live_calls=live,
        outcome=outcome,
        scoped_live=not outside
        and live == update["api"].get("rakuten", 0) == 1
        and outcome.removeprefix("corrected_") in ("empty", "returned"),
    )
