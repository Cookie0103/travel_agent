"""用京都快照的全部路线做离线暂存与重放，不访问模型或供应商。"""

import re
import sys
from collections import Counter
from collections.abc import Callable, Coroutine
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from sqlalchemy import URL

from backend.domain.commitments import stated_visits
from backend.domain.itinerary import ItineraryProposal, ProposedItem, RouteInput, RouteLeg
from backend.domain.opening_hours import TOKYO
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.domain.visit_policy import signals
from backend.persistence.database import configuration, database_url
from backend.persistence.temporary import temporary_database
from backend.providers.routes_fixture import RouteRate, load_routes
from backend.services.catalog import CatalogService
from backend.services.planning import PlanningService
from backend.tools.grounding import grounded_fields
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import TravelToolExecutor
from eval.core.cases import Case
from eval.core.database import DatabaseEvaluation, database_evaluation, selector_runner
from eval.evolve.request_recovery import requires_confirmation
from eval.evolve.visit_revision import P356_UTTERANCES
from eval.v3.stage_replay import CheckedStage, StagePair, capture, require_fixture
from scripts.devtools.rsi_pairs import Row

TODAY = date(2026, 10, 24)
type Prepare = Callable[[TravelRequest, str], Row]
type Scenario = Literal["tight", "open", "late"]
SCENARIOS: tuple[Scenario, ...] = ("tight", "open", "late")


def explicit_patch(current: TravelRequest, text: str) -> Row:
    """只对本实验的两成人、无其他限制的遗漏补丁做事前修复。"""
    base: Row = {"expected_revision": current.revision, "set": {"adults": 2}}
    if current.adults not in (None, 2):
        raise ValueError("该注入补丁仅适用于两名成人的实验")
    if current.hard_constraints or current.soft_constraints or current.segments:
        return base
    actor = ConversationRequestPatch.model_validate(base)
    tags, clause = signals(actor, text, current)
    if "deferred" in tags or requires_confirmation(text):
        return base
    if "pace" not in tags:
        clause = text.strip().rstrip("。")
        if "，" in clause:
            prefix, clause = clause.split("，", 1)
            if not re.fullmatch(
                r"[0-9零一二两三四五六七八九十]+(?:位|名|个)?(?:大人|成人)", prefix
            ) or not grounded_fields(actor, ("adults",), prefix, current, today=TODAY):
                return base
    values = stated_visits(clause)
    if len(values) != 1 or clause not in (f"{values[0]}必去", f"必去{values[0]}"):
        return base
    return {
        "expected_revision": current.revision,
        "set": {"adults": 2, "hard_constraints": [f"必去：{values[0]}"]},
        "explicit_fields": ["hard_constraints"],
    }


async def sample(
    business: DatabaseEvaluation,
    rate: RouteRate,
    *,
    reverse: bool,
    scenario: Scenario,
    user_text: str = "请排京都行程。",
    policy: SkillConfig | None = None,
    known_party: bool = True,
    prepare: Prepare | None = None,
) -> StagePair:
    require_fixture(business)
    # 仅限临时库的快照日期窗口，证据过期仍按实际时间判。
    business.travel.today = lambda: TODAY
    case = Case(
        case_id="kyoto-stage-replay",
        source="offline Kyoto route table",
        adaptation="replay check",
        input=user_text,
        initial_state={
            "request": dict(
                city="京都",
                start_date="2026-11-03",
                end_date="2026-11-04",
                adults=2 if known_party else None,
                child_ages=[],
                rooms=1,
                transport=rate.transport,
            )
        },
    )
    context = await business.prepare(case)
    request = await business.travel.read_request(context)
    if policy is not None:
        tools = TravelToolExecutor(business.travel)
        tools.configure_skills(policy, evaluation=True)
        action = await tools.execute(
            context,
            "update_travel_request",
            prepare(request, await business.travel.trusted_user_text(context))
            if prepare
            else {"expected_revision": request.revision, "set": {"adults": 2}},
        )
        if action.code is not None:
            raise ValueError(f"离线登记失败 {action.code}")
        previous = request
        request = await business.travel.read_request(context)
        delta = int(not known_party or bool(request.hard_constraints))
        if (
            request.adults != 2
            or request.revision != previous.revision + delta
            or request.model_dump(exclude={"revision", "adults", "hard_constraints"})
            != previous.model_dump(exclude={"revision", "adults", "hard_constraints"})
        ):
            raise ValueError("实验补丁意外改变请求或版本")
    catalog = CatalogService(business.travel)
    places = [
        (await catalog.get(context, "places", entity)).evidence[0] for entity in rate.endpoints
    ]
    first, last = places[::-1] if reverse else places
    start = datetime(2026, 11, 3, 16 if scenario == "late" else 10, tzinfo=TOKYO)
    departure = start + timedelta(hours=1)
    leg = RouteLeg(
        from_evidence_id=first.evidence_id, to_evidence_id=last.evidence_id, departure=departure
    )
    records = await PlanningService(business.travel).routes(
        context, RouteInput(expected_revision=request.revision, legs=(leg,))
    )
    second = departure + timedelta(minutes=5 if scenario == "tight" else rate.minutes + 20)
    proposal = ItineraryProposal(
        expected_revision=request.revision,
        items=(
            ProposedItem(place_evidence_id=first.evidence_id, start=start, end=departure),
            ProposedItem(
                place_evidence_id=last.evidence_id,
                start=second,
                end=second + timedelta(hours=1),
                route_evidence_id=records[0].evidence_id,
            ),
        ),
    )
    return await capture(business, context, proposal)


def _visit_status(stage: CheckedStage) -> str:
    checks = [c.status for c in stage.report.checks if c.code == "must_visit"]
    expected = ("必去：二条城",) if checks else ()
    if len(checks) > 1 or stage.state.request.hard_constraints != expected:
        raise ValueError("登记结果和暂存检查不一致")
    if checks:
        expected_status = (
            "verified" if "osm:way/57111281" in _itinerary(stage).stops else "conflict"
        )
        if checks[0] != expected_status:
            raise ValueError("必去核验与实际地点不一致")
    return checks[0] if checks else "absent"


class Schedule(NamedTuple):
    stops: tuple[str, ...]
    times: tuple[tuple[datetime, datetime], ...]
    cost: tuple[Decimal, Decimal]


def _itinerary(stage: CheckedStage) -> Schedule:
    # 每次独立准备会产生新 UUID，比较地点实体、时刻和费用。
    records = {r.evidence_id: r.entity_id for r in stage.state.records}
    return Schedule(
        tuple(records[i.place_evidence_id] for i in stage.state.proposal.items),
        tuple((i.start, i.end) for i in stage.state.proposal.items),
        (stage.report.known_cost, stage.report.estimated_cost),
    )


async def visit_probe(business: DatabaseEvaluation, rates: tuple[RouteRate, ...]) -> Row:
    """三句手写原话，直接走授权的工具事务。每种排程复用同一句话。"""
    from scripts.live.triangle import monthly_policy, treatment

    require_fixture(business)
    policies = {
        "off": SkillConfig(),
        "fixed": treatment(),
        "learned": monthly_policy(),
        "explicit": SkillConfig(),
    }
    return {
        k: await registration_probe(
            business,
            rates,
            policies,
            known_party=k == "unchanged",
            prepare={"explicit": explicit_patch},
        )
        for k in ("unchanged", "new")
    }


async def registration_probe(
    business: DatabaseEvaluation,
    rates: tuple[RouteRate, ...],
    policies: dict[str, SkillConfig],
    *,
    known_party: bool,
    prepare: dict[str, Prepare],
    utterances: dict[str, str] | None = None,
) -> Row:
    texts = P356_UTTERANCES if utterances is None else utterances
    results: Row = {}
    for label, text in texts.items():
        part: Row = {}
        baseline: dict[tuple[tuple[str, str], str, bool], tuple[Schedule, Schedule]] = {}
        for name, policy in policies.items():
            station_losses = 0
            dropped_target = 0
            protected_target = 0
            changed_stops = 0
            changed_time = 0
            changed_cost = 0
            first: Counter[str] = Counter()
            final: Counter[str] = Counter()
            for rate in rates:
                for reverse in (False, True):
                    row = await sample(
                        business,
                        rate,
                        reverse=reverse,
                        scenario="open",
                        user_text=text,
                        policy=policy,
                        known_party=known_party,
                        prepare=prepare.get(name),
                    )
                    key = (rate.endpoints, rate.transport, reverse)
                    initial, after = _itinerary(row.before), _itinerary(row.final)
                    raw, other = baseline.setdefault(key, (initial, after))
                    if raw != initial:
                        raise ValueError("同一排程的地点、时刻或费用起点不同")
                    original_ids, final_ids = initial.stops, after.stops
                    if tuple(x for x in original_ids if x in final_ids) != final_ids:
                        raise ValueError("暂存重复、新增或调换站点")
                    target = "osm:way/57111281"
                    station_losses += int(len(final_ids) < len(original_ids))
                    dropped_target += int(target in original_ids and target not in final_ids)
                    protected_target += int(target in final_ids and target not in other.stops)
                    changed_stops += int(final_ids != other.stops)
                    changed_time += int(after.times != other.times)
                    changed_cost += int(after.cost != other.cost)
                    first[_visit_status(row.before)] += 1
                    final[_visit_status(row.final)] += 1
            part[name] = dict(
                first=dict(first),
                final=dict(final),
                station_losses=station_losses,
                dropped_target=dropped_target,
                protected_target=protected_target,
                changed_stops=changed_stops,
                changed_time=changed_time,
                changed_cost=changed_cost,
            )
        results[label] = part
    return results


async def exercise(url: URL) -> Row:
    rates, digest = load_routes()
    status: Counter[str] = Counter()
    changed = 0
    async with database_evaluation(url) as business:
        for rate in rates:
            for reverse in (False, True):
                for scenario in SCENARIOS:
                    pair = await sample(business, rate, reverse=reverse, scenario=scenario)
                    status[pair.before.report.status + "->" + pair.final.report.status] += 1
                    changed += pair.before.state.proposal != pair.final.state.proposal
        visits = await visit_probe(business, rates)
    return dict(
        registration=visits,
        scope="kyoto_fixture_stage_replay",
        route_table_sha256=digest,
        pairs=len({frozenset(r.endpoints) for r in rates}),
        rates=len(rates),
        replayed=status.total(),
        changed=changed,
        transitions=dict(status),
    )


def run_sample(task: Callable[[URL], Coroutine[Any, Any, Row]] = exercise) -> Row:
    # 迁移器把健康检查写到标准输出，统一入口的标准输出只保留 JSON。
    with (
        redirect_stdout(sys.stderr),
        temporary_database(database_url(configuration()), "eval") as db,
        selector_runner() as runner,
    ):
        return runner.run(task(db))
