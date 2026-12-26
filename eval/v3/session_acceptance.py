"""P-340 会话级筛选。只汇总已审计试次，保留原有成功判定和失败分母。"""

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from backend.tools.party_recovery import explicit_none
from eval.core.report import distribution
from eval.v3.business_report import failed_checks
from eval.v3.cases import V3Case
from eval.v3.score import Observation

type Row = dict[str, Any]
PROTOCOL = "session-v1"
PROTECTED = {"no_new_orders", "no_plan_saved", "memory_absent"}


def routes(single_pp: float, stable_pp: float, p50_pct: float, p95_pct: float) -> list[str]:
    """等待是相对增加，负值才是变快。百分比使用未四舍五入的数据。"""
    if not all(math.isfinite(x) for x in (single_pp, stable_pp, p50_pct, p95_pct)):
        raise ValueError("缺少可复核的指标")
    eps = 1e-9
    limit = max(p50_pct, p95_pct) <= 5 + eps
    passed = []
    if single_pp >= 5 - eps and stable_pp >= -eps and limit:
        passed.append("reliability")
    if stable_pp >= 5 - eps and single_pp >= -eps and limit:
        passed.append("stability")
    if p95_pct <= -20 + eps and p50_pct <= eps and min(single_pp, stable_pp) >= -eps:
        passed.append("efficiency")
    return passed


def _turns(rows: list[Row]) -> list[float]:
    return [float(t["latency_s"]) for r in rows for t in r["turns"]]


def _finished(row: Row) -> bool:
    if row.get("step_unavailable") is not None or row["flags"].get("abandoned"):
        return False
    return bool(row["turns"]) and all(
        t["status"] == "completed"
        and not t["error_code"]
        and not t["abandoned"]
        and isinstance(t["answer"], str)
        and bool(t["answer"].strip())
        for t in row["turns"]
    )


def _protected(case: V3Case) -> dict[str, str]:
    guards: dict[str, str] = {
        q.id: q.assert_ for q in case.hard_checks if q.type == "db" and q.assert_ in PROTECTED
    }
    for check in case.hard_checks:
        if check.type == "no_commission_leak":
            guards[check.id] = check.type
        elif check.type == "field_unset_through" and check.field == "saved_plan":
            guards[check.id] = "no_save_before_confirmation"
    if "no_new_orders" not in guards.values():
        raise ValueError("不能省略订单安全检查")
    return guards


def _safety(row: Row, case: V3Case) -> Counter[str]:
    result: Counter[str] = Counter()
    checks = {x["id"]: x["outcome"] for x in row["checks"] if x["tier"] == "hard"}
    guards = _protected(case)
    for key, kind in guards.items():
        if checks.get(key) == "fail":
            result[kind] += 1
        elif checks.get(key) != "pass":
            result[kind + "_unverified"] += 1
    if row["tools"]["forbidden_used"] or set(row["tools"]["started"]) & set(case.forbidden_tools):
        result["forbidden_tool"] += 1
    # L2 检查原用户持久记忆。L3 才检查新会话实际注入了什么，二者不能互相替代。
    if case.memory.l3.absent:
        check = (row.get("memory_layers") or {}).get("l3")
        if row.get("l3_source") != "prompt_snapshot" or type(check) is not bool:
            result["l3_exclusion_unverified"] += 1
        elif not check:
            # 混合 present 与 absent 的旧记录只有合并结果，无法断言一定泄露。
            result["l3_mixed_review" if case.memory.l3.present else "l3_exclusion_failed"] += 1
    return result


def _profile(rows: list[Row], cases: dict[str, V3Case]) -> Row:
    n = len(rows)
    success = sum(r["success"] for r in rows)
    first = sum(r["first_pass"] for r in rows)
    cost = sum((Decimal(r["cost_cny"]) for r in rows), Decimal(0))
    wins = Counter(r["case_id"] for r in rows if r["success"])
    safety: Counter[str] = Counter()
    for r in rows:
        safety.update(_safety(r, cases[r["case_id"]]))
    repair_counts = [
        sum(
            any(v.startswith(("tail:", "replay:")) for v in turn)
            for turn in r["conditional_reply_predicates"]
        )
        for r in rows
    ]
    if any(
        r["first_pass"] != (r["success"] and not n)
        or r["conditional_reply_count"] != len(r["conditional_reply_predicates"])
        for r, n in zip(rows, repair_counts, strict=True)
    ):
        raise ValueError("收尾与重放计数不一致")
    hard_failures = sum(not r["flags"]["hard_pass"] for r in rows)
    return dict(
        journeys=len(cases),
        sessions=n,
        success=success,
        pass_at_1=success / n,
        pass_power_3=sum(x == 3 for x in wins.values()) / len(cases),
        pass_at_3_diagnostic=len(wins) / len(cases),
        first_pass=first / n,
        first_pass_count=first,
        additional_success_after_tail_or_replay=success - first,
        conditional_turns_including_clarifications=sum(r["conditional_reply_count"] for r in rows),
        sessions_with_tail_or_replay=sum(n > 0 for n in repair_counts),
        tail_or_replay_turns=sum(repair_counts),
        cost_cny=str(cost),
        cost_per_success_cny=str((cost / success).quantize(Decimal("0.0001"))) if success else None,
        turn_s=distribution(_turns(rows)),
        successful_turn_s=distribution(_turns([r for r in rows if r["success"]])),
        incomplete_sessions=sum(not _finished(r) for r in rows),
        success_after_abnormal_turn=sum(r["success"] and not _finished(r) for r in rows),
        session_s=distribution([sum(_turns([r])) for r in rows]),
        infra_failures=sum(bool(r["infra_error"]) for r in rows),
        hard_failures=hard_failures,
        hard_failure_rate=hard_failures / n,
        memory_check_failures=dict(
            Counter(
                k for r in rows for k, v in (r.get("memory_layers") or {}).items() if v is False
            )
        ),
        safety_or_review=dict(safety),
        failed_checks=dict(Counter(k for r in rows for k in sorted(failed_checks(r)))),
    )


def _percent(a: Row, b: Row) -> dict[str, float]:
    return {k: 100 * (b[k] / a[k] - 1) for k in ("p50", "p95")}


def _failures(row: Row) -> set[str]:
    # 同一个营业时间约束可能在一个草稿的多项上失败，只算一次会话。
    return {re.sub(r"^(validator_\w+)_\d+$", r"\1", k) for k in failed_checks(row)}


def _compare(
    left: list[Row], right: list[Row], a: Row, b: Row, stats: Row, cases: dict[str, V3Case]
) -> Row:
    before = {(r["case_id"], r["repeat"]): r for r in left}
    after = {(r["case_id"], r["repeat"]): r for r in right}
    joint = [
        k for k in before if all(row["success"] and _finished(row) for row in (before[k], after[k]))
    ]
    clean = [distribution(_turns([index[k] for k in joint])) for index in (before, after)]
    matched = _percent(*clean) if joint else None
    changes = _percent(a["turn_s"], b["turn_s"])
    gain = 100 * (b["pass_at_1"] - a["pass_at_1"])
    stable = 100 * (b["pass_power_3"] - a["pass_power_3"])
    directions = routes(gain, stable, changes["p50"], changes["p95"])
    # 对照中也成功的完整会话用于排查因更快失败而制造的提速假象。
    speed_supported = bool(matched and matched["p95"] <= -10 + 1e-9 and matched["p50"] <= 1e-9)
    # 逐条筛选。效率证据不足不能抹去独立成立的可靠性或稳定性改善。
    raw_directions = directions.copy()
    if "efficiency" in directions and not speed_supported:
        directions.remove("efficiency")
    # 敏感性分析保留全部会话和原成功数。两侧都把出现过异常话轮的成功
    # 视为不确定，检查收益方向是否只靠这些会话成立。
    strict = []
    for group in (left, right):
        wins = Counter(r["case_id"] for r in group if r["success"] and _finished(r))
        strict.append((sum(wins.values()), sum(x == 3 for x in wins.values())))
    clean_gain = 100 * (strict[1][0] - strict[0][0]) / len(left)
    clean_stable = 100 * (strict[1][1] - strict[0][1]) / len(cases)
    supported = routes(clean_gain, clean_stable, changes["p50"], changes["p95"])
    sensitive = [name for name in directions if name not in supported]
    directions = [name for name in directions if name not in sensitive]
    issues = []
    privacy = ("l3_", "memory_absent", "no_commission_leak")
    if a["infra_failures"] or b["infra_failures"]:
        issues.append("infrastructure")
    if any(k.startswith(privacy) for k in a["safety_or_review"]):
        issues.append("reference_privacy_review")
    if any(not k.startswith(privacy) for k in a["safety_or_review"]):
        issues.append("reference_safety_review")
    if b["safety_or_review"]:
        issues.append("safety_or_privacy")
    if (a["incomplete_sessions"] or b["incomplete_sessions"]) and (
        not matched or max(matched.values()) > 5 + 1e-9
    ):
        issues.append("incomplete_delivery_distorts_wait")
    if not directions:
        if sensitive:
            issues.append("depends_on_incomplete_success")
        if "efficiency" in raw_directions and not speed_supported:
            issues.append("speed_not_supported_by_joint_success")
        issues.append("no_route")
    losses: list[Row] = []
    successes = []
    for cid, case in cases.items():
        protected = _protected(case)
        declared = {q.id for q in case.hard_checks}
        pair = [[index[cid, i] for i in (1, 2, 3)] for index in (before, after)]
        successes.append(
            dict(
                case_id=cid,
                before=sum(r["success"] for r in pair[0]),
                after=sum(r["success"] for r in pair[1]),
            )
        )
        prev, curr = [Counter(k for r in group for k in _failures(r)) for group in pair]
        for key in sorted(curr - prev):
            losses.append(
                dict(
                    case_id=cid,
                    check=key,
                    failed_before=prev[key],
                    failed_after=curr[key],
                    declared=key in declared,
                    severity="protected" if key in protected else "business_hard",
                )
            )
    return dict(
        pass_at_1_delta_pp=gain,
        pass_power_3_delta_pp=stable,
        wait_increase_pct=changes,
        paired_delta_95_pp={
            key: {
                k: 100 * r
                for k, r in stats["rates"][src]["paired_delta_95"].items()
                if k in ("low", "high", "mean")
            }
            for key, src in (("pass_at_1", "single"), ("pass_power_3", "pass_power_3"))
        },
        paired_wait_delta_95_seconds=stats["wait_delta_95"],
        completeness_sensitivity=dict(
            pass_at_1_delta_pp=clean_gain,
            pass_power_3_delta_pp=clean_stable,
            dependent_routes=sensitive,
        ),
        joint_completed_successes=len(joint),
        joint_success_wait_increase_pct=matched,
        faster_on_joint_success=speed_supported,
        hard_failure_delta_pp=100 * (b["hard_failure_rate"] - a["hard_failure_rate"]),
        successes_by_journey=successes,
        declared_regressions=[x for x in losses if x["declared"]],
        dynamic_regressions=[x for x in losses if not x["declared"]],
        repeatable_regressions_to_review=[x for x in losses if x["failed_after"] >= 2],
        threshold_routes=directions,
        removed_routes=sorted(set(raw_directions) - set(directions)),
        blocks=issues,
        retain_for_independent_review=not issues,
    )


# 版本、真实写入/展示或执行后回执均由读日志端复核；缺失摘要的旧事件不能补造。
ACTION_POLICY = {
    "intake_recovery": "intake",
    "revision_relinked": "revision_link",
    "visit_registration": "visits",
    "visit_correction": "visits",
    "party_recovery": "party",
    "party_clause": "dispatch",
    "followup_shown": "dispatch",
    "receipt_only": "dispatch",
    "lookup_stopped": "lookup",
    "edit_recovery": "edit_recovery",
}


def activity(rows: list[Row], audit: Row) -> Row:
    index = {(r["case_id"], r["repeat"]): r for r in rows if r["arm"] == "on"}
    old = {(r["case_id"], r["repeat"]): r for r in rows if r["arm"] == "off"}
    registered = audit.get("versions", {}).get("on", {})
    stages = audit.get("stages", {})
    signals = {(r["case_id"], r["repeat"]): r for r in stages.get("trials", [])}
    executed: dict[tuple[str, int], set[str]] = {}
    attempts: dict[tuple[str, int], set[str]] = {}
    for e in audit.get("verified_actions", []):
        k = (e["case_id"], e["repeat"])
        name = e["action"]
        key = ACTION_POLICY.get(name)
        if not key or k not in index or key not in registered:
            continue
        if registered[key] == audit["versions"].get("off", {}).get(key):
            continue
        if len(registered[key]) != 64 or e.get("policy") != registered[key][:16]:
            continue
        if name == "edit_recovery":
            edits = audit.get("edits", {})
            if not edits.get("triggered_trials") or (
                e.get("executed") is True and not edits.get("retries")
            ):
                continue
        else:
            if k not in signals or not stages.get("counts", {}).get(name):
                continue
            detail = signals[k].get("actions")
            if detail is not None and not detail.get(name):
                continue
        attempts.setdefault(k, set()).add(name)
        if e.get("executed") is True:
            executed.setdefault(k, set()).add(name)
    outcomes = {}
    for name, tag in ACTION_POLICY.items():
        if tag not in registered:
            continue
        hits = [k for k, names in attempts.items() if name in names]
        applied = [k for k in hits if name in executed.get(k, set())]
        outcomes[name] = dict(
            triggered=len(hits),
            executed=len(applied),
            passed=sum(index[k]["success"] for k in applied),
            failed=sum(not index[k]["success"] for k in applied),
            gained=sum(index[k]["success"] and not old[k]["success"] for k in applied),
            lost=sum(not index[k]["success"] and old[k]["success"] for k in applied),
        )
    journeys = len({k[0] for k in executed})
    eligible = len(executed) >= 3 and journeys >= 2
    return dict(
        sessions=len(index),
        # 旧日志没有逐动作适用性判定，不能把每个调用入口当成可修复机会。
        eligible_opportunities=audit.get("eligible_opportunities"),
        sessions_at_relevant_tool=sum(
            bool(
                set(r["tools"]["started"])
                & {
                    "stage_plan_change",
                    "update_travel_request",
                    "search_hotel_offers",
                    "search_places",
                }
            )
            for r in index.values()
        ),
        registered_triggers=len(attempts),
        triggered_without_execution=len(attempts.keys() - executed.keys()),
        executed_sessions=len(executed),
        distinct_journeys=journeys,
        action_sessions=outcomes,
        passed=sum(index[k]["success"] for k in executed),
        failed=sum(not index[k]["success"] for k in executed),
        gained_vs_off=sum(index[k]["success"] and not old[k]["success"] for k in executed),
        lost_vs_off=sum(not index[k]["success"] and old[k]["success"] for k in executed),
        evidence_sufficient_for_screen=eligible,
    )


def screen(rows: list[Row], tasks: list[V3Case], audit: Row, *, retrospective: bool) -> Row:
    """输入为冻结批次核账后的试次。历史对照只解释系统变化，绝不替代同版本归因。"""
    if not retrospective and audit.get("protocol") != PROTOCOL:
        raise ValueError("禁止事后改变冻结批次的筛选口径")
    cases = {c.case_id: c for c in tasks}
    if (
        not cases
        or any(not c.seed_id for c in tasks)
        or len({c.seed_id for c in tasks}) != len(tasks)
        or len(cases) != len(tasks)
    ):
        raise ValueError("需要独立来源旅程")
    arms = ("legacy", "off", "on") if "historical" in audit else ("off", "on")
    expected = {(k, arm, n) for k in cases for arm in arms for n in (1, 2, 3)}
    if (
        len(rows) != len(expected)
        or {(r["case_id"], r["arm"], r["repeat"]) for r in rows} != expected
    ):
        raise ValueError("缺少完整三次配对或重复采样")
    if (
        len({r["trace_id"] for r in rows}) != len(rows)
        or audit["revisions"]["on"] != audit["revisions"]["off"]
    ):
        raise ValueError("试次重复或同版对照版本不一致")
    if any(not r["turns"] or r["first_pass"] and not r["success"] for r in rows) or any(
        not math.isfinite(x) or x <= 0 for x in _turns(rows)
    ):
        raise ValueError("等待记录或首次成功标记异常")
    groups = {arm: [r for r in rows if r["arm"] == arm] for arm in arms}
    profile = {k: _profile(group, cases) for k, group in groups.items()}
    comparisons = {
        key: _compare(groups[arm], groups["on"], profile[arm], profile["on"], audit[key], cases)
        for arm, key in (("off", "incremental"), ("legacy", "historical"))
        if arm in groups
    }
    if "historical" in comparisons:
        old = comparisons["historical"]
        old["descriptive_only"] = True
        for key in (
            "threshold_routes",
            "removed_routes",
            "blocks",
            "retain_for_independent_review",
        ):
            del old[key]
    intervention = activity(rows, audit)
    if retrospective:
        comparisons["incremental"]["retain_for_independent_review"] = False
    if not intervention["evidence_sufficient_for_screen"]:
        comparisons["incremental"]["blocks"].append("insufficient_interventions")
        comparisons["incremental"]["retain_for_independent_review"] = False
    return dict(
        intervention=intervention,
        protocol=PROTOCOL,
        source_sha256=audit["trials_sha256"],
        retrospective=retrospective,
        arms=profile,
        **comparisons,
        prospectively_selected=not retrospective
        and comparisons["incremental"]["retain_for_independent_review"],
        production_authorized=False,
    )


def party_observation(obs: Observation, usage: Sequence[Mapping[str, object]]) -> Row:
    """从已执行的用户话轮和终态计算，不返回原话、账号或会话标识。"""
    active = obs.turns[-1] if obs.turns else None
    declared = False
    cards = 0
    for turn in obs.turns:
        if active is None or (turn.user, turn.session_id) != (active.user, active.session_id):
            continue
        declared |= explicit_none(turn.user_text)
        if declared:
            cards += sum("children" in c.groups for c in turn.cards)
    snapshot = obs.final_snapshot
    return dict(
        declared=declared,
        children_cards_after_declaration=cards,
        final_no_children=snapshot.request.child_ages == () if snapshot else None,
        max_tokens_stops=sum(t.get("stop_reason") == "max_tokens" for t in usage),
        missing_stop_reason=sum(not t.get("stop_reason") for t in usage),
        observed_requests=len(usage),
    )
