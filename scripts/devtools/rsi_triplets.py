"""按同一旅程三次全部通过计算得失，保留所有零分题和原稳定题的损失。"""

import json

from eval.v3.cases import ROOT
from scripts.devtools.rsi_benchmark import PUBLIC, benchmark, delta
from scripts.devtools.rsi_benchmark import stable_needed as stable_needed
from scripts.devtools.rsi_cards import cards
from scripts.devtools.rsi_history import blockers
from scripts.devtools.rsi_pairs import Row, Wins, audit, counts
from scripts.devtools.rsi_receipts import audit_replies


def movement(before: Wins, after: Wins) -> Row:
    change = delta(before, after)
    n = len(before)
    old, new = counts(before), counts(after)
    matrix = [[0] * 4 for _ in range(4)]
    for cid, w in before.items():
        matrix[w][after[cid]] += 1
    return dict(
        journeys=n,
        needed=stable_needed(n),
        by_wins=old["by_wins"],
        after_by_wins=new["by_wins"],
        matrix=matrix,
        before_stable=old["stable"],
        after_stable=new["stable"],
        gained=sorted(c for c in before if before[c] < 3 and after[c] == 3),
        lost=sorted(c for c in before if before[c] == 3 and after[c] < 3),
        # 保住现有成功，优先修复差距最小的旅程，给出必要改动的下界。
        minimum_session_repairs=sum(sorted(3 - w for w in before.values())[: stable_needed(n)]),
        beyond_near_misses=max(0, stable_needed(n) - old["stable"] - old["by_wins"][2]),
        reaches_65=100 * new["stable"] >= 65 * n,
        delta_pp={k: change[k + "_pp"] for k in ("pass_power_3", "pass_at_1", "pass_at_3")},
    )


def near_misses(rows: list[Row], before: Wins) -> dict[str, list[str]]:
    """只报告可核验的原因类别。工具问题、陈述错误都不能当成排程问题。"""
    expected = {c for c, w in before.items() if w == 2}
    result = {}
    for r in rows:
        cid = r["case_id"]
        if r["arm"] != "legacy" or cid not in expected or r["success"]:
            continue
        reasons = blockers(r)
        if r["flags"]["false_claim"]:
            reasons.update("claim_" + name for name in r["claim_violations"])
        if not r["flags"]["tool_ok"]:
            reasons.update("forbidden_" + name for name in r["tools"]["forbidden_used"])
        if cid in result or not reasons:
            raise ValueError("原系统差一次的旅程与失败记录不匹配")
        result[cid] = sorted(reasons)
    if result.keys() != expected:
        raise ValueError("缺少原系统差一次的失败记录")
    return result


def triplets(*, verify_local: bool) -> Row:
    reports = audit(verify_local=verify_local)
    evidence = benchmark(reports, verify_local=verify_local)
    batches = {}
    same_version = {}
    for n in PUBLIC:
        name = f"P-{n}"
        arms = reports[name]["arms"]
        original = arms["legacy"]["wins"]
        stats = movement(original, arms["on"]["wins"])
        same_version[name] = movement(arms["off"]["wins"], arms["on"]["wins"])
        if verify_local:
            path = ROOT / f".cache/p{n}-paired/trials.jsonl"
            rows = list(map(json.loads, path.read_bytes().splitlines()))
            stats["near_misses"] = near_misses(rows, original)
            stats["retrospective_wording"] = audit_replies(path.parent, rows, original)
        batches[name] = stats
    target = reports["P-339"]["arms"]["legacy"]["wins"]
    retired = evidence["retired"]
    evidence_summary: Row = {}
    if verify_local:
        local: Row = cards()
        trials = {(t["case_id"], t["repeat"]): t for t in local["trials"]}
        eligible = retired["candidate"]["attempts"]
        evidence_summary = dict(
            summary=local["summary"],
            coverage=local["coverage"],
            name_match_in_possible_attempts=[k for k in eligible if trials[k]["visible_match"]],
            name_match_without_truncation=[
                k for k in eligible if trials[k]["visible_complete_match"]
            ],
        )
    return dict(
        primary="pass_power_3",
        visible_cards=evidence_summary,
        single_drafts=completion(),
        target_percent=65,
        needed_for_30=stable_needed(30),
        historical_reference=evidence["P-339"],
        historical_movements=batches,
        same_version_movements=same_version,
        p339_potential_stable_only={
            k: sorted(set(retired[k]["new_stable"]) & target.keys())
            for k in ("candidate", "schedule")
        },
        new_real_journeys=0,
        decision="offline_only",
        blocks=["no_new_real_triplets", "single_draft_only", "no_increment_over_fixed_in_p355"],
    )


def check_development(part: Row, sources: dict[str, str], targets: set[str]) -> None:
    """每题只注入一份初稿，全体任务的来源、缺项与查询额度分别复算。"""
    if (
        not targets <= sources.keys()
        or part["tasks"] != len(sources)
        or part["source_by_task"] != sources
        or part["sources"] != len(set(sources.values()))
        or part["eligible"] != len(targets)
        or part["eligible_sources"] != len({sources[k] for k in targets})
        or part["unavailable"] != sorted(sources.keys() - targets)
        or part["arms"].keys() != {"off", "fixed", "provider_fixed", "learned"}
    ):
        raise ValueError("开发任务、来源或可构造初稿清单不完整")
    for name, arm in part["arms"].items():
        flags = arm["outcomes"]
        if (
            flags.keys() != targets
            or arm["gaps"].keys() != targets
            or any(type(v) is not bool or v == bool(arm["gaps"][k]) for k, v in flags.items())
            or arm["passed"] != sum(flags.values())
            or arm["queried"] != sorted(set(arm["queried"]) & targets)
            or len(arm["queried"]) != arm["queries"]
            or type(arm["queries"]) is not int
            or not 0 <= arm["queries"] <= (0 if name == "off" else len(targets))
        ):
            raise ValueError("开发初稿结果或查询预算不符")
    fixed, learned = (part["arms"][n]["outcomes"] for n in ("provider_fixed", "learned"))
    if (
        sorted(k for k in targets if learned[k] and not fixed[k]) != part["gained"]
        or sorted(k for k in targets if fixed[k] and not learned[k]) != part["lost"]
    ):
        raise ValueError("开发初稿的逐题得失不符")


def completion() -> Row:
    from eval.evolve.draft_completion import report
    from eval.evolve.draft_examples import dataset

    result: Row = report()
    if result["scope"] != "development_draft_completion" or result["decision"] != "stop":
        raise ValueError("单份开发初稿不能用于整场三次验收")
    seen: set[str] = set()
    for split in ("reflection", "validation"):
        sources, rows = dataset(split)
        if seen.intersection(sources.values()):
            raise ValueError("反思与验证来源交叉")
        seen.update(sources.values())
        part = result[split]
        check_development(part, sources, set(rows))
        strong, learned = (part["arms"][name] for name in ("provider_fixed", "learned"))
        part["extra_queries_vs_provider_fixed"] = learned["queries"] - strong["queries"]
    return result
