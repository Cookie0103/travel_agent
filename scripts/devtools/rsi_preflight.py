"""请求写入前的统一离线筛选。真实会话、注入遗漏和可干预估计严格分开。"""

import argparse
import json
from dataclasses import asdict
from hashlib import sha256

from eval.evolve import party
from eval.evolve.request_recovery import (
    BASE,
    DIRECT,
    RULE,
    Policy,
    examples,
    preview,
    previous,
    propose,
)
from eval.v3.business_report import failed_checks
from eval.v3.cases import ROOT
from eval.v3.phase2_split import Split, frozen_cases
from eval.v3.session_acceptance import _finished
from scripts.devtools.rsi_actions import update_turns
from scripts.devtools.rsi_pairs import Row, Wins, audit

# 本次按关组试次顺序封存匹配到的更新话轮。只存合计摘要，不上传原话。
UPDATE_DIGESTS = {
    337: "b28f690a5848a5376d348edcb7491f12f1b8ebb92915f2b8907fd9c0fd695de8",
    338: "5a4e3baf36311df390118533c3646bb01aa00008035b6be35ca7096aeec64201",
    339: "d52d95de584b633bebfe3d348ecc7c2bc2b404d640d2db50cf28797267a40ad2",
}
TARGET_PP = 7
type Sessions = dict[tuple[str, int], set[str]]


def required(n: int) -> tuple[int, int]:
    """三次独立重复。只向上取整所需净增数。"""
    if n <= 0:
        raise ValueError("没有可比较的旅程")
    return (3 * n * TARGET_PP + 99) // 100, (n * TARGET_PP + 99) // 100


def delta(before: Wins, after: Wins) -> Row:
    if before.keys() != after.keys() or any(
        type(w) is not int or not 0 <= w <= 3 for arm in (before, after) for w in arm.values()
    ):
        raise ValueError("逐旅程三次试验不匹配")
    n = len(before)
    single, stable = required(n)
    net = sum(after.values()) - sum(before.values())
    fixed = sum(w == 3 for w in after.values()) - sum(w == 3 for w in before.values())
    return dict(
        journeys=n,
        pass_at_1_pp=100 * net / (3 * n),
        pass_power_3_pp=100 * fixed / n,
        meets_both=net >= single and fixed >= stable,
    )


def eligible(failed: Sessions, covered: Sessions) -> tuple[set[tuple[str, int]], set[str]]:
    """同场所有硬失败都在覆盖之内才有机会。任一失败重复不在内就不能转稳。"""
    eligible = {k for k, v in failed.items() if v and v <= covered.get(k, set())}
    blocked = {cid for cid, i in failed.keys() - eligible}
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


def blockers(row: Row) -> set[str]:
    """字段检查以外的任一失败也阻止该会话直接转好，不能靠补写清除。"""
    fields = {
        "child-ages": "ages",
        "child_ages": "ages",
        "req-child-ages": "ages",
        "must_visit": "visit",
    }
    reasons = {fields.get(c, c) for c in failed_checks(row)}
    flags = row["flags"]
    if (
        flags["tool_ok"] is not True
        or flags["memory_ok"] is not True
        or not all(row["memory_layers"].values())
        or flags["false_claim"] is not False
        or row["infra_error"] is not None
        or not _finished(row)
    ):
        reasons.add("other")
    return reasons


def historical(number: int, policy: Policy, sources: set[str]) -> Row:
    """仅诊断已退役的关组。调用方已用 audit 核对原始文件、版本、试次和评分。"""
    directory = ROOT / f".cache/p{number}-paired"
    rows = [
        json.loads(line)
        for line in (directory / "trials.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    turns = update_turns(directory, rows)
    if sha256(json.dumps(sorted(turns.items())).encode()).hexdigest() != UPDATE_DIGESTS[number]:
        raise ValueError("对照话轮与本次封存摘要不一致")
    cases = {(r["case_id"], r["seed_id"]) for r in rows if r["arm"] == "off"}
    seeds = {seed for _, seed in cases}
    if (
        not all(seeds)
        or len(cases) != len(seeds)
        or len(seeds) * 3 != len(turns)
        or sources & seeds
    ):
        raise ValueError("关组缺少独立来源")
    sources.update(seeds)
    failed: Sessions = {}
    for row in rows:
        if row["arm"] != "off":
            continue
        reasons = blockers(row)
        if row["success"] != (not reasons):
            raise ValueError("完整失败集合与原判不一致")
        if reasons:
            failed[row["case_id"], row["repeat"]] = reasons
    simple: Sessions = {}
    candidate: Sessions = {}
    different = 0
    for key, messages in turns.items():
        for text in messages:
            base, rule, rsi = (preview(p, text) for p in (BASE, DIRECT, policy))
            different += int(rule != rsi)
            for i, field in enumerate(("ages", "visit")):
                if rule[i] != base[i]:
                    simple.setdefault(key, set()).add(field)
                if rsi[i] != base[i]:
                    candidate.setdefault(key, set()).add(field)
    n = len(turns) // 3
    return dict(
        journeys=n,
        sessions=len(turns),
        update_sessions=sum(map(bool, turns.values())),
        update_turns=sum(map(len, turns.values())),
        failed_sessions=len(failed),
        relevant_failures=sum(bool(v & {"ages", "visit"}) for v in failed.values()),
        rule_changes=len(simple),
        rsi_changes=len(candidate),
        different_turns=different,
        perfect_two_field_repair=opportunity(failed, dict.fromkeys(failed, {"ages", "visit"})),
        **compare_opportunity(failed, simple, candidate),
        required=required(n),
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


def experiment(*, verify_local: bool) -> Row:
    policy = propose()
    dev = {split: inspect_development(policy, split) for split in ("reflection", "validation")}
    reports = audit(verify_local=verify_local)
    measured = {}
    for name, report in reports.items():
        arms = report["arms"]
        if "off" in arms:
            measured[name] = delta(arms["off"]["wins"], arms["on"]["wins"])
    sources: set[str] = set()
    history = (
        {f"P-{k}": historical(k, policy, sources) for k in UPDATE_DIGESTS} if verify_local else {}
    )
    blocks = screen(dev, history)
    return dict(
        target_pp=TARGET_PP,
        required_for_30=required(30),
        policy=asdict(policy) | {"visits": policy.visits.model_dump(mode="json")},
        measured_previous_policies=measured,
        injected_development=dev,
        injected_on_logged_updates=history,
        blocks=blocks,
        decision="stop" if blocks else "review_only",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-local", action="store_true")
    args = parser.parse_args()
    report = experiment(verify_local=args.verify_local)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["blocks"]:
        raise SystemExit(1)
