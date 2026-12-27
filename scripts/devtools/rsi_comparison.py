"""原系统和冻结 RSI 两组。只读旧成绩，离线动作另列，绝不触发模型。"""

import json
from decimal import Decimal

from sqlalchemy import URL

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.domain.visit_policy import VisitProgram, recover
from backend.tools.grounding import _integer, grounded_fields
from backend.tools.party_clause import _PARTY_SIZE
from eval.evolve.visit_replay import DAY
from eval.evolve.visit_revision import experiment, propose
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from scripts.devtools.rsi_actions import observed_turns
from scripts.devtools.rsi_benchmark import JOURNEYS, PUBLIC, benchmark, stable_needed
from scripts.devtools.rsi_pairs import EVIDENCE, Row, audit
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
    program: VisitProgram, actions: frozenset[str], opportunities: set[tuple[str, int]]
) -> Row:
    from scripts.devtools.rsi_cards import cards

    archive: Row = cards()
    trials = {(trial["case_id"], trial["repeat"]): trial for trial in archive["trials"]}
    outcomes = []
    total = 0
    for number in PUBLIC:
        d = ROOT / f".cache/p{number}-paired"
        rows = list(map(json.loads, (d / "trials.jsonl").read_bytes().splitlines()))
        turns = observed_turns(d, d.parent / f"p{number}-live.log", rows, arm="legacy")
        for key, messages in turns.items():
            total += len(messages)
            if key not in opportunities:
                continue
            updates = []
            for i, t in enumerate(messages, 1):
                if "update_ok" not in t.outcomes:
                    continue
                n = _party(t.text)
                registered = False
                if n is not None:
                    p = _apply(TravelRequest(adults=n), t.text, program, actions)
                    registered = bool(p.set_fields.hard_constraints)
                updates.append(dict(turn=i, party_supported=n is not None, proposed=registered))
            outcomes.append(
                dict(
                    case_id=key[0],
                    repeat=key[1],
                    visible=trials[key]["catalog_match"],
                    updates=updates,
                )
            )
    if {(r["case_id"], r["repeat"]) for r in outcomes} != opportunities:
        raise ValueError("退役原系统更新回执不全")
    return dict(scope="hypothetical_unchanged_adults", observed_turns=total, attempts=outcomes)


def comparison(*, verify_local: bool, check_registration: bool = False) -> Row:
    if file_hash(FROZEN) != DIGEST:
        raise ValueError("三次全过历史证据变化")
    reports = audit(verify_local=verify_local)
    evidence = benchmark(reports, verify_local=verify_local)
    old = evidence["P-339"]
    arms = reports["P-339"]["arms"]
    historical = dict(
        batch="P-339",
        journeys=old["journeys"],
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
    result: Row = dict(
        arms=["original", "frozen_rsi"],
        primary="pass_power_3",
        needed_for_30=stable_needed(JOURNEYS),
        target_percent=dict(pass_power_3=65, pass_at_1=68, pass_at_3=[79, 82]),
        planned_sessions=planned,
        projected_cny=f"{estimate:.2f}",
        historical=historical,
        historical_clue=dict(missing_checks=len(opportunities), visible=observed),
        learning=record,
        new_real_journeys=0,
        decision="offline_only",
        blocks=["injected_state_only", "no_end_to_end_replay", "no_frozen_live_candidate"],
    )
    if verify_local:
        result["retired_probe"] = _local(program, actions, opportunities)
    if check_registration:
        from scripts.devtools.rsi_stage_sample import run_sample

        result["kyoto_tool_probe"] = run_sample(lambda url: registration(url, program, actions))
    return result
