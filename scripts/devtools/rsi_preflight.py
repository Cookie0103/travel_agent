"""默认复核 P-365 同题前后结果。历史诊断和合成专项仅在显式指定时运行。"""

import argparse
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from eval.evolve import party, request_delivery
from eval.evolve.request_recovery import (
    BASE,
    DIRECT,
    RULE,
    Policy,
    examples,
    fit,
    preview,
    previous,
)
from eval.v3.phase2_split import Split, frozen_cases
from scripts.devtools.rsi_actions import TrialKey
from scripts.devtools.rsi_benchmark import TARGET_PP, Sessions, benchmark
from scripts.devtools.rsi_benchmark import delta as delta
from scripts.devtools.rsi_benchmark import required as required
from scripts.devtools.rsi_history import FIELDS, UPDATE_DIGESTS, Session, history
from scripts.devtools.rsi_pairs import Row, audit


def eligible(failed: Sessions, covered: Sessions) -> tuple[set[tuple[str, int]], set[str]]:
    """同场所有硬失败都在覆盖之内才有机会。任一失败重复不在内就不能转稳。"""
    eligible = {k for k, v in failed.items() if v and v <= covered.get(k, set())}
    blocked = {cid for (cid, i), reasons in failed.items() if reasons and (cid, i) not in eligible}
    return eligible, {cid for cid, _ in eligible} - blocked


def opportunity(failed: Sessions, covered: Sessions) -> tuple[int, int]:
    sessions, stable = eligible(failed, covered)
    return len(sessions), len(stable)


def compare_opportunity(failed: Sessions, simple: Sessions, candidate: Sessions) -> Row:
    before, stable_before = eligible(failed, simple)
    after, stable_after = eligible(failed, candidate)
    return dict(
        rule_opportunities=(len(before), len(stable_before)),
        rsi_opportunities=(len(after), len(stable_after)),
        extra=(len(after - before), len(stable_after - stable_before)),
        lost=(len(before - after), len(stable_before - stable_after)),
    )


def inspect_development(policy: Policy, split: Split = "validation") -> Row:
    """按整题计分。未标注的背景话轮也须保持不误改。"""
    tasks = frozen_cases(split)
    rows = examples(split)
    arms = {"base": BASE, "rule": RULE, "direct": DIRECT, "previous": previous(), "rsi": policy}
    missed: dict[str, set[str]] = {name: set() for name in arms}
    targets = {t.task for t in rows if t.expected != (None, ())}
    regressions = 0
    wrong = 0
    for t in rows:
        states = {name: preview(p, t.text) for name, p in arms.items()}
        for name, state in states.items():
            if state != t.expected:
                missed[name].add(t.task)
        if any(
            value != empty and value != target
            for value, empty, target in zip(states["rsi"], (None, ()), t.expected, strict=True)
        ):
            wrong += 1
        if states["rsi"] != t.expected and t.expected in states.values():
            regressions += 1
    extra = targets.intersection(*(missed[a] for a in arms if a != "rsi")) - missed["rsi"]
    negatives = [x for x in party.examples(split) if x.family == "counterexample"]
    return dict(
        tasks=len(tasks),
        sources=len({t.seed_id for t in tasks}),
        turns=len(rows),
        labelled_tasks=len(targets),
        regressions=regressions,
        **{name: len(targets - incorrect) for name, incorrect in missed.items()},
        extra_tasks=len(extra),
        extra_sources=len({t.source for t in rows if t.task in extra}),
        wrong=wrong,
        negative_errors=sum(preview(policy, x.text)[0] is not None for x in negatives),
    )


def replay_session(session: Session, policy: Policy) -> Row:
    """按同一条已发生的用户消息对照。额外的时机和时间字段只用于诊断。"""
    updates: dict[str, set[str]] = {"direct": set(), "rsi": set()}
    traces = {
        name: request_delivery.trace(p, session.turns)
        for name, p in (("base", BASE), ("direct", DIRECT), ("rsi", policy))
    }
    coverage = {name: sorted(result.covered) for name, result in traces.items()}
    evidence = []
    for i, turn in enumerate(session.turns, 1):
        base, rule, candidate = (preview(p, turn.text) for p in (BASE, DIRECT, policy))
        changes = {}
        for name, result in (("direct", rule), ("rsi", candidate)):
            fields = {
                field
                for field, old, new in zip(("ages", "visit"), base, result, strict=True)
                if old != new
            }
            changes[name] = sorted(fields)
            if turn.invoked:
                updates[name].update(fields)
        fixed, learned = (traces[k].steps[i - 1] for k in ("direct", "rsi"))
        evidence.append(
            dict(
                turn=i,
                calls=turn.outcomes,
                invoked=turn.invoked,
                suggested=learned.actions,
                simulated_gaps=learned.gaps,
                observable=learned.observed,
                same_step=learned == fixed,
                **changes,
                different=rule != candidate,
            )
        )
    # 旧口径保留实际启动更新时的双字段上界。全程模拟另记撤销、拒绝和草稿时序。
    two = {"ages", "visit"}
    final = traces["direct"].covered
    return dict(
        repeat=session.key[1],
        failed=sorted(session.failed),
        absent_checks=session.absent_checks,
        turns=evidence,
        direct=sorted(updates["direct"]),
        rsi=sorted(updates["rsi"]),
        remaining=sorted(session.failed - updates["rsi"]),
        all_turns=sorted(two & final),
        delivery=coverage,
        missing=sorted(session.failed - traces["rsi"].covered),
    )


def historical(replays: dict[TrialKey, Row]) -> Row:
    """保留原有更新话轮口径。逐条诊断和总表共用一次计算。"""
    failed = {key: set(r["failed"]) for key, r in replays.items() if r["failed"]}
    updates = [t for r in replays.values() for t in r["turns"] if t["invoked"]]
    simple = {k: set(r["direct"]) for k, r in replays.items() if r["direct"]}
    candidate = {k: set(r["rsi"]) for k, r in replays.items() if r["rsi"]}
    n = len(replays) // 3
    return dict(
        journeys=n,
        sessions=len(replays),
        update_sessions=sum(any(t["invoked"] for t in r["turns"]) for r in replays.values()),
        update_turns=len(updates),
        failed_sessions=len(failed),
        relevant_failures=sum(bool(v & {"ages", "visit"}) for v in failed.values()),
        rule_changes=len(simple),
        rsi_changes=len(candidate),
        different_turns=sum(t["different"] for t in updates),
        perfect_two_field_repair=opportunity(failed, dict.fromkeys(failed, {"ages", "visit"})),
        **compare_opportunity(failed, simple, candidate),
        required=required(n),
    )


def diagnostic(replays: dict[TrialKey, Row]) -> Row:
    """历史失败项固定，仅估计同一强规则在各时点、各范围的覆盖上界。"""
    failed = {key: set(r["failed"]) for key, r in replays.items() if r["failed"]}
    turns = [t for r in replays.values() for t in r["turns"]]

    def scope(field: str) -> Sessions:
        return {key: set(r[field]) for key, r in replays.items()}

    def arm(name: str) -> Sessions:
        return {key: set(r["delivery"][name]) for key, r in replays.items()}

    full = arm("direct")
    missing = {
        k: v - {FIELDS.get(c, c) for c in replays[k]["absent_checks"]} for k, v in full.items()
    }
    never = {cid for cid, n in Counter(c for c, _ in failed).items() if n == 3}

    def first_hits(coverage: Sessions) -> set[str]:
        """只数原先三场全败、现在至少有一场所有阻塞项可覆盖的旅程。"""
        return {cid for cid, _ in eligible(failed, coverage)[0]} & never

    fixed_hits, rsi_hits = first_hits(full), first_hits(arm("rsi"))
    candidates, possible = eligible(failed, full)
    stable_trials = [k for k in candidates if k[0] in possible]
    return dict(
        scope="optimistic_only",
        user_turns=len(turns),
        tool_returns=dict(Counter(call for t in turns for call in t["calls"])),
        updates_only=opportunity(failed, scope("direct")),
        all_turns=opportunity(failed, scope("all_turns")),
        no_intervention=opportunity(failed, arm("base")),
        **compare_opportunity(failed, full, arm("rsi")),
        different_steps=sum(not t["same_step"] for t in turns),
        proposed_actions=dict(Counter(a for t in turns for a in t["suggested"])),
        minus={
            f: opportunity(failed, {k: v - {f} for k, v in full.items()})
            for f in ("visit", "ages", "arrival_boundary", "departure_boundary")
        },
        possible_stable=sorted(possible),
        failures_to_stabilize=len(stable_trials),
        absent_checks_to_stabilize=dict(
            Counter(c for k in stable_trials for c in replays[k]["absent_checks"])
        ),
        absent_checks_total=dict(Counter(c for r in replays.values() for c in r["absent_checks"])),
        if_checks_stay_missing=opportunity(failed, missing),
        pass_at_3=dict(
            previously_zero=len(never),
            updates_only=sorted(first_hits(scope("direct"))),
            all_turns=sorted(first_hits(scope("all_turns"))),
            direct=sorted(fixed_hits),
            rsi=sorted(rsi_hits),
            extra=sorted(rsi_hits - fixed_hits),
            lost=sorted(fixed_hits - rsi_hits),
            if_checks_stay_missing=sorted(first_hits(missing)),
        ),
        required=required(len(replays) // 3),
    )


def case_report(case_id: str, name: str, replays: dict[TrialKey, Row], report: Row) -> Row:
    repeats = [replays[case_id, i] for i in (1, 2, 3)]
    return dict(
        case_id=case_id,
        batch=name,
        measured={k: arm["wins"][case_id] for k, arm in report["arms"].items()},
        repeats=repeats,
        possible_stable=all(not r["remaining"] for r in repeats)
        and any(r["failed"] for r in repeats),
        different_turns=sum(t["different"] for r in repeats for t in r["turns"] if t["invoked"]),
    )


def screen(development: dict[str, Row], history: dict[str, Row]) -> list[str]:
    blocks = []
    if development.keys() != {"reflection", "validation"}:
        blocks.append("missing_development_split")
    if any(d["regressions"] or d["wrong"] or d["negative_errors"] for d in development.values()):
        blocks.append("development_regression")
    if any(d["extra_sources"] < 2 for d in development.values()):
        blocks.append("insufficient_increment_over_rule")
    if history.keys() != {f"P-{n}" for n in UPDATE_DIGESTS}:
        return [*blocks, "missing_update_receipts"]
    # 同一候选在去重后的关组输入上数机会，不相加不同版本的实测分数。
    need = required(sum(h["journeys"] for h in history.values()))
    if any(
        sum(h["perfect_two_field_repair"][i] for h in history.values()) < need[i] for i in (0, 1)
    ):
        blocks.append("scope_cannot_reach_target_with_other_failures_fixed")
    if any(sum(h["rsi_opportunities"][i] for h in history.values()) < need[i] for i in (0, 1)):
        blocks.append("insufficient_direct_opportunities")
    if any(any(h["lost"]) for h in history.values()) or not any(
        h["extra"][0] for h in history.values()
    ):
        blocks.append("no_lossless_session_increment")
    return blocks


def experiment(*, verify_local: bool, case_id: str | None = None) -> Row:
    policy, steps = fit()
    dev = {split: inspect_development(policy, split) for split in ("reflection", "validation")}
    reports = audit(verify_local=verify_local)
    measured = {}
    historical_systems = {}
    for name, report in reports.items():
        arms = report["arms"]
        if "legacy" in arms:
            historical_systems[name] = delta(arms["legacy"]["wins"], arms["on"]["wins"])
        if "off" in arms:
            measured[name] = delta(arms["off"]["wins"], arms["on"]["wins"])
    batches = {}
    replays = {}
    example = None
    for number, sessions in history(reports, verify_local=verify_local):
        name = f"P-{number}"
        batch = {s.key: replay_session(s, policy) for s in sessions}
        batches[name] = historical(batch)
        replays.update(batch)
        if case_id and (case_id, 1) in batch:
            example = case_report(case_id, name, batch, reports[name])
    if case_id is not None and example is None:
        raise ValueError("仅允许查询已退役的 P-337、P-338、P-339 关组旅程")
    blocks = screen(dev, batches)
    delivery_dev = request_delivery.report(policy)
    delivery = diagnostic(replays)
    if any(delivery["lost"]) or delivery["pass_at_3"]["lost"] or not delivery["extra"][0]:
        blocks.append("no_lossless_delivery_increment")
    if any(
        got < need
        for got, need in zip(delivery["rsi_opportunities"], delivery["required"], strict=True)
    ):
        blocks.append("insufficient_delivery_opportunities")
    if delivery_dev["controls"]["errors"] or any(
        d["gained_sources"] < 2 or d["lost"] or d["background_errors"]
        for d in (delivery_dev["reflection"], delivery_dev["validation"])
    ):
        blocks.append("delivery_development_not_cleared")
    if not verify_local:
        blocks.append("local_receipts_not_verified")
    return dict(
        benchmark=benchmark(reports, verify_local=verify_local),
        target_pp=TARGET_PP,
        p351_required_for_30=required(30),
        policy=asdict(policy) | {"visits": policy.visits.model_dump(mode="json")},
        search=[
            dict(
                parent_actions=s.parent.party_actions,
                parent_frame=s.parent.frame,
                proposed_actions=s.proposal.party_actions,
                proposed_frame=s.proposal.frame,
                targets=s.targets,
                protected=s.protected,
                fixed=s.fixed,
                remaining=s.remaining,
                regressed=s.regressed,
                vetoes=s.vetoes,
                accepted=s.accepted,
            )
            for s in steps
        ],
        measured_previous_policies=measured,
        historical_systems=historical_systems,
        injected_development=dev,
        injected_on_logged_updates=batches,
        delivery_development=delivery_dev,
        delivery_diagnostic=delivery,
        case=example,
        blocks=blocks,
        decision="stop" if blocks else "review_only",
    )


def explain(report: Row) -> str:
    case = report["case"]
    labels = {
        "ages": "儿童年龄或无儿童",
        "base": "关闭",
        "direct": "固定",
        "rsi": "学习",
        "visit": "必去地点",
        "must_visit": "必去地点",
        "arrival_boundary": "抵达时间",
        "departure_boundary": "离开时间",
        "update_ok": "更新正常返回",
        "draft_ok": "暂存正常返回",
        "update_rejected": "更新未成功",
        "draft_rejected": "暂存未成功",
        "propose_update": "建议补写",
        "verify_update": "核对更新",
        "verify_draft": "核对草稿",
        "refresh_hotel": "复核住宿适用性",
        "revalidate_draft": "重新校验草稿",
        "respect_rejection": "保持拒绝",
        "clarify": "澄清",
    }
    lines = [
        f"{case['batch']} · {case['case_id']}（三次完整会话）",
        "历史实测成功次数  " + "  ".join(f"{k}={v}/3" for k, v in case["measured"].items()),
        "回执只说明工具返回。以下建议来自同一初始状态的漏填模拟，不能改变历史判分。",
    ]

    def display(fields: list[str]) -> str:
        return "、".join(labels.get(f, f) for f in fields) or "无"

    for r in case["repeats"]:
        lines.append(f"第 {r['repeat']} 次  原判失败项  {display(r['failed'])}")
        lines.append(f"  草稿缺少校验记录  {display(r['absent_checks'])}")
        for t in r["turns"]:
            lines.append(
                f"  轮 {t['turn']}  更新及暂存回执 {display(t['calls'])}  "
                f"条件 {display(t['observable'])}  候选建议 {display(t['suggested'])}"
            )
        lines.append(f"  只在更新时补两个字段仍缺  {display(r['remaining'])}")
        lines.append(
            "  全程模拟覆盖  "
            + "  ".join(f"{labels[k]}={display(v)}" for k, v in r["delivery"].items())
        )
        lines.append(f"  模拟后仍超出范围  {display(r['missing'])}")
    d = report["delivery_diagnostic"]
    lines.append(
        f"全批 {d['user_turns']} 个话轮，固定规则与候选的步骤差异 {d['different_steps']} 轮"
    )
    lines.append(
        f"全批决定  {report['decision']}  候选相对固定规则新增、损失的整场机会为"
        f"  {d['extra'][0]}、{d['lost'][0]}"
    )
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-local", action="store_true")
    parser.add_argument("--reflection-archive", type=Path, help="只接受已登记的 P3-B1 反思归档")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--legacy-comparison", action="store_true", help="仅复算旧版离线对照")
    mode.add_argument(
        "--registration", action="store_true", help="两组复核，另在临时评测库复演登记与暂存"
    )
    mode.add_argument(
        "--intent-delivery", action="store_true", help="临时数据库中各复演一次退役旅程"
    )
    mode.add_argument(
        "--delivery-gaps", action="store_true", help="复算退役旅程的交付缺口与干预范围"
    )
    mode.add_argument(
        "--known-regression", action="store_true", help="原十二条完整旅程单次开发回归与实际费用"
    )
    mode.add_argument("--route-feedback", action="store_true", help="首轮选路失败后的授权与预算")
    mode.add_argument("--route-choice", action="store_true", help="仅合成路网的等上限两段选路")
    mode.add_argument(
        "--stability-goal", action="store_true", help="主表只比较原系统与完整 RSI，三次全过至少 65%"
    )
    mode.add_argument("--outcomes", action="store_true", help="同批原判、交付口径及两层离线候选")
    mode.add_argument("--sample-review", action="store_true", help="复核一次开发采集与排程候选")
    mode.add_argument("--delivery", action="store_true", help="隔离库运行完整开发脚本与已展示反例")
    mode.add_argument("--history", action="store_true", help="仅复现 P-351 已封存的历史诊断")
    mode.add_argument(
        "--triplets", action="store_true", help="仅复现 P-356 已封存的三次得失和补站实验"
    )
    mode.add_argument(
        "--stage-replay", action="store_true", help="在隔离 PostgreSQL 评测库核对京都初稿前后回放"
    )
    mode.add_argument("--repair", action="store_true", help="复核原系统、整场失败与同预算补写对照")
    mode.add_argument("--draft", action="store_true", help="附加初次暂存前的合成排程与等预算对照")
    mode.add_argument("--stability", action="store_true", help="附加已授权临时改线的三份全过对照")
    mode.add_argument("--case", help="显示一条已退役旅程，例如 biz-plan-001")
    args = parser.parse_args()
    if args.reflection_archive and not (args.verify_local and args.delivery):
        parser.error("排程归档只随 --delivery --verify-local 核验")
    try:
        if args.delivery_gaps:
            from scripts.devtools.rsi_delivery_gaps import report as gap_report

            report = gap_report(verify_local=args.verify_local)
        elif args.intent_delivery:
            from scripts.devtools.rsi_intent_delivery import audit as intent_audit
            from scripts.devtools.rsi_stage_sample import run_sample

            report = run_sample(intent_audit)
        elif args.route_feedback:
            from scripts.devtools.rsi_route_feedback import report as feedback_report

            report = feedback_report()
        elif args.route_choice:
            from scripts.devtools.rsi_routes import report as route_report

            report = route_report()
        elif args.stability_goal:
            from scripts.devtools.rsi_outcomes import stability_report

            report = stability_report(verify_local=args.verify_local)
        elif args.outcomes:
            from scripts.devtools.rsi_outcomes import comparison_report

            report = comparison_report(verify_local=args.verify_local)
        elif args.sample_review:
            from scripts.devtools.rsi_sample_review import EVIDENCE, review

            report = (
                review()
                if args.verify_local
                else json.loads((EVIDENCE / "rsi-development8.json").read_bytes())
            )
        elif args.triplets or args.stage_replay:
            from scripts.devtools.rsi_triplets import triplets

            report = triplets(verify_local=args.verify_local)
            if args.stage_replay:
                from scripts.devtools.rsi_stage_sample import run_sample

                report["fixture_replay"] = run_sample()
        elif args.repair:
            from scripts.devtools.rsi_repair import inspect_repair

            source = audit(verify_local=args.verify_local)
            report = inspect_repair(
                benchmark(source, verify_local=args.verify_local), verify_local=args.verify_local
            )
        elif args.history or args.draft or args.stability or args.case is not None:
            report = experiment(verify_local=args.verify_local, case_id=args.case)
        elif args.registration or args.delivery or args.legacy_comparison:
            from scripts.devtools.rsi_comparison import comparison

            report = comparison(
                verify_local=args.verify_local,
                check_registration=args.registration,
                check_delivery=args.delivery,
            )
        else:
            from scripts.devtools.rsi_regression_review import latest

            report = latest(verify_local=args.verify_local)
        if args.reflection_archive:
            from scripts.devtools.rsi_coverage import scheduling_reflection

            report["scheduling_reflection"] = scheduling_reflection(args.reflection_archive)
        if args.draft:
            from scripts.devtools.rsi_drafts import audit_drafts

            report["synthetic_drafts"] = audit_drafts()
        if args.stability:
            from scripts.devtools.rsi_stability import audit_stability

            report["synthetic_stability"] = audit_stability()
    except ValueError as error:
        parser.error(str(error))
    print(explain(report) if args.case else json.dumps(report, ensure_ascii=False, indent=2))
    if report["blocks"]:
        raise SystemExit(1)
