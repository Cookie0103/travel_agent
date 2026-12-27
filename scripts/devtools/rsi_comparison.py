"""原系统和冻结 RSI 两组。只读旧成绩，离线动作另列，绝不触发模型。"""

import json
from collections import Counter
from decimal import Decimal

from sqlalchemy import URL

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.domain.visit_policy import VisitProgram, recover
from backend.tools.grounding import _integer, grounded_fields
from backend.tools.party_clause import _PARTY_SIZE
from eval.evolve import visit_context
from eval.evolve.visit_replay import DAY
from eval.evolve.visit_revision import experiment, propose
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from scripts.devtools.rsi_actions import observed_turns
from scripts.devtools.rsi_benchmark import (
    JOURNEYS,
    PUBLIC,
    benchmark,
    joint_minimum,
    required,
    stable_needed,
)
from scripts.devtools.rsi_coverage import (
    ceiling,
    detailed,
    hotel_counts,
    review_events,
)
from scripts.devtools.rsi_pairs import EVIDENCE, Row, audit, counts
from scripts.devtools.rsi_triplets import movement

FROZEN = EVIDENCE / "monthly/stability-triplets.json"
DIGEST = "b3fece9e803399e77c8876d4612af27214ac96f83dc7e346d9920095f5967838"


def _apply(
    current: TravelRequest, text: str, program: VisitProgram, actions: frozenset[str]
) -> ConversationRequestPatch:
    """重建同人数空更新。此处无题号、期望或后续卡片。"""
    actor = ConversationRequestPatch.model_validate(
        {"expected_revision": current.revision, "set": {"adults": current.adults}}
    )
    attempt = propose(actor, text, current, program, actions)
    patch, _ = recover(attempt, text, current, DAY, program)
    if patch != actor and (
        patch.explicit_fields != ("hard_constraints",)
        or "hard_constraints"
        not in grounded_fields(patch, patch.explicit_fields, text, current, today=DAY)
        or patch.expected_revision != current.revision
        or patch.clear
        or patch.remove_hard_constraints
        or patch.set_fields.model_dump(exclude={"hard_constraints"})
        != actor.set_fields.model_dump(exclude={"hard_constraints"})
    ):
        raise ValueError("越过原话或空更新的权限")
    return patch


async def registration(url: URL, program: VisitProgram, actions: frozenset[str]) -> Row:
    from backend.providers.routes_fixture import load_routes
    from backend.tools.skill_config import SkillConfig
    from eval.core.database import database_evaluation
    from scripts.devtools.rsi_stage_sample import registration_probe

    def prepare(req: TravelRequest, text: str) -> Row:
        return _apply(req, text, program, actions).model_dump(
            mode="json", by_alias=True, exclude_unset=True
        )

    async with database_evaluation(url) as business:
        return await registration_probe(
            business,
            load_routes()[0],
            {"before": SkillConfig(), "evolved": SkillConfig()},
            known_party=True,
            prepare={"evolved": prepare},
            utterances={
                "direct": "必去：二条城。",
                "pace": "二条城必须去，不想走太多路。",
                "deferred": "仅供参考，二条城必去。",
            },
        )


def _party(text: str) -> int | None:
    """只在本轮原话能唯一支持一个成人数时模拟重复写入。"""
    # 只读数量在前且有明确成人单位的短语，避免把“成人和一个孩子”读成一名成人。
    counts = {
        _integer(m[1])
        for m in _PARTY_SIZE.finditer(text)
        if m[0].endswith(("成人", "大人", "成年人"))
    }
    if len(counts) != 1:
        return None
    n = counts.pop()
    if n is None or not 1 <= n <= 12:
        return None
    actor = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": n}})
    return n if grounded_fields(actor, ("adults",), text, today=DAY) else None


def _local(
    program: VisitProgram,
    actions: frozenset[str],
    opportunities: set[tuple[str, int]],
    samples: list[tuple[str, int]],
) -> Row:
    from eval.evolve import delivery_guard
    from eval.evolve.receipt_replay import _turns, event_index
    from scripts.devtools.rsi_cards import cards

    guard = delivery_guard.report()
    checks: Counter[str] = Counter()

    archive: Row = cards()
    trials = {(trial["case_id"], trial["repeat"]): trial for trial in archive["trials"]}
    outcomes = []
    total = 0
    policy = visit_context.fit()
    hotels: Counter[str] = Counter()
    failures = {}
    changes = []
    for number in PUBLIC:
        d = ROOT / f".cache/p{number}-paired"
        rows = list(map(json.loads, (d / "trials.jsonl").read_bytes().splitlines()))
        owners = _turns(d, {r["trace_id"]: r for r in rows if r["arm"] == "legacy"})
        events = event_index(d.parent / f"p{number}-legacy/.cache/sessions", owners)
        revisions = review_events(d, rows, events, frozenset(guard["actions"]), checks)
        hotels.update(hotel_counts(d, rows, events))
        failures.update(
            {(r["case_id"], r["repeat"]): detailed(r) for r in rows if r["arm"] == "legacy"}
        )
        turns = observed_turns(d, d.parent / f"p{number}-live.log", rows, arm="legacy")
        for key, messages in turns.items():
            total += len(messages)
            updates = []
            for i, t in enumerate(messages, 1):
                rev = revisions[*key, i]
                if len(rev) != t.outcomes.count("update_ok"):
                    raise ValueError("更新事件和进程回执不一致")
                reason = "no_successful_update"
                if "update_ok" not in t.outcomes:
                    updates.append(
                        dict(
                            turn=i,
                            parent_proposed=False,
                            candidate_proposed=False,
                            candidate_reason=reason,
                            revisions=rev,
                        )
                    )
                    continue
                n = _party(t.text)
                registered = False
                reason = "party_unresolved"
                if n is not None:
                    if key in opportunities:
                        samples.append((t.text, n))
                    p = _apply(TravelRequest(adults=n), t.text, program, actions)
                    registered = bool(p.set_fields.hard_constraints)
                    actor = ConversationRequestPatch.model_validate(
                        {"expected_revision": 0, "set": {"adults": n}}
                    )
                    reason = visit_context.diagnose(actor, t.text, TravelRequest(adults=n), policy)
                    if reason == "register":
                        changes.append([*key, i])
                updates.append(
                    dict(
                        turn=i,
                        party_supported=n is not None,
                        parent_proposed=registered,
                        candidate_proposed=reason in {"register", "parent"},
                        candidate_reason=reason,
                        revisions=rev,
                    )
                )
            if key not in opportunities:
                continue
            outcomes.append(
                dict(
                    case_id=key[0],
                    repeat=key[1],
                    visible=trials[key]["catalog_match"],
                    actor_available=False,
                    update_calls=sum(t.outcomes.count("update_ok") for t in messages),
                    stage_calls=sum(t.outcomes.count("draft_ok") for t in messages),
                    updates=updates,
                )
            )
    if {(r["case_id"], r["repeat"]) for r in outcomes} != opportunities:
        raise ValueError("退役原系统更新回执不全")
    return dict(
        scope="hypothetical_unchanged_adults",
        observed_turns=total,
        attempts=outcomes,
        proposed_in_all=changes,
        hotels=dict(hotels),
        draft_evidence=archive["summary"],
        receipts=dict(checks),
        guard=guard,
        optimistic_only=ceiling(failures),
        failures=[[c, i, sorted(v)] for (c, i), v in sorted(failures.items()) if v],
    )


async def development(url: URL, samples: list[tuple[str, int]]) -> Row:
    from eval.core.database import database_evaluation
    from eval.v3.delivery_replay import delivery_replay
    from eval.v3.stage_replay import first_updates, visit_updates

    async with database_evaluation(url) as business:
        result = await delivery_replay(business)
        result["fixture_first_turn"] = {
            "reflection": await first_updates(business, "reflection"),
            "validation": await first_updates(business, "validation"),
        }
        if samples:
            result["update_probe"] = await visit_updates(business, samples)
        return result


def comparison(
    *, verify_local: bool, check_registration: bool = False, check_delivery: bool = False
) -> Row:
    if file_hash(FROZEN) != DIGEST:
        raise ValueError("三次全过历史证据变化")
    reports = audit(verify_local=verify_local)
    evidence = benchmark(reports, verify_local=verify_local, reference_batch=338)
    old = evidence["P-338"]
    arms = reports["P-338"]["arms"]
    historical = dict(
        batch="P-338",
        journeys=old["journeys"],
        trials_sha256=reports["P-338"]["source_sha256"],
        original=old["legacy"],
        frozen_rsi=old["on"],
        original_revision=old["revision"],
        candidate_revision=arms["on"]["revision"],
        delta=old["on_minus_legacy"],
        movement=movement(arms["legacy"]["wins"], arms["on"]["wins"]),
    )
    opportunities = set(evidence["retired"]["candidate"]["absent_visit"])
    archive = json.loads(FROZEN.read_bytes())
    observed = archive["visible_cards"]["name_match_in_possible_attempts"]
    if not observed or not {tuple(x) for x in observed} <= opportunities:
        raise ValueError("缺少已安排但未核实必去条件的历史故障")
    program, actions, record = experiment()
    if sorted(actions) != record["actions"] or program.model_dump(mode="json") != record["program"]:
        raise ValueError("执行策略与自动筛选记录不符")
    planned = 2 * 3 * JOURNEYS
    budget = evidence["budget"]
    estimate = Decimal(budget["historical_cny"]) * planned / budget["sessions"]
    single, hits = required(JOURNEYS)
    retired = evidence["retired"]
    wins = {k: 3 - len(missing) for k, missing in retired["missing"].items()}
    n = len(wins)
    needed = stable_needed(n)
    result: Row = dict(
        arms=["original", "frozen_rsi"],
        primary="pass_power_3",
        needed_for_30=stable_needed(JOURNEYS),
        target_percent=dict(pass_power_3=65, pass_at_1=[65, 69], pass_at_3=[65, 69]),
        required_net=dict(pass_power_3=1, pass_at_1=single, pass_at_3=hits),
        retired=dict(
            **counts(wins),
            journeys=n,
            needed=needed,
            minimum_joint_repairs=joint_minimum(counts(wins)["by_wins"]),
            minimum_session_repairs=sum(sorted(3 - w for w in wins.values())[:needed]),
            missing=retired["missing"],
            registration_upper_bound=retired["candidate"],
        ),
        limit_cny="25.00",
        planned_sessions=planned,
        projected_cny=f"{estimate:.2f}",
        historical=historical,
        historical_clue=dict(missing_checks=len(opportunities), visible=observed),
        learning=record,
        visit_context=visit_context.report(),
        new_real_journeys=0,
        decision="offline_only",
        blocks=["injected_state_only", "no_end_to_end_replay", "no_frozen_live_candidate"],
    )
    samples: list[tuple[str, int]] = []
    if verify_local:
        result["retired_probe"] = _local(program, actions, opportunities, samples)
    if check_delivery or check_registration:
        from scripts.devtools.rsi_stage_sample import run_sample
    if check_delivery:
        result["delivery"] = run_sample(lambda url: development(url, samples))
        result["delivery"]["disposition"] = (
            "reject_no_observed_missing_panel"
            if verify_local and result["retired_probe"]["hotels"]["missed"] == 0
            else "unverified"
        )
        result["blocks"].remove("no_end_to_end_replay")
        result["blocks"].append("no_verified_coverage_on_retired_sessions")
    if check_registration:
        result["kyoto_tool_probe"] = run_sample(lambda url: registration(url, program, actions))
    return result
