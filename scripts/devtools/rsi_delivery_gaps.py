"""退役整组检查。保持历史原判，单列交付敏感性和干预范围，禁止生成新版成绩。"""

import json
from collections import Counter
from hashlib import sha256

from eval.evolve.stability_target import minimum_wins, requirements
from scripts.devtools.rsi_outcomes import TRANSCRIPTS, comparison_report, retired_outcomes
from scripts.devtools.rsi_pairs import EVIDENCE, Row

TRANSCRIPTS_BY_BATCH = {
    337: "57528abfd369a13b602a75a7ed73ecfcc5982fc432e576aa35088930a3ec4d3b",
    338: TRANSCRIPTS,
    339: "d17e3a6e2d56bd6c7bb52f9b407a09b6ed9abe0ebcee9a90f7530727e5866fbf",
}
ARCHIVE = EVIDENCE / "monthly" / "delivery-gaps.json"


def summarize(rows: list[Row]) -> Row:
    selected = [r for r in rows if r["arm"] in ("legacy", "on")]
    cases = {r["case_id"] for r in selected}
    keys = {(r["arm"], r["case_id"], r["repeat"]) for r in selected}
    if (
        not cases
        or len(keys) != len(selected)
        or keys != {(arm, case, i) for arm in ("legacy", "on") for case in cases for i in (1, 2, 3)}
    ):
        raise ValueError("需要完整且唯一的配对试次")
    summary: Row = {}
    for arm in ("legacy", "on"):
        trials = [r for r in selected if r["arm"] == arm]
        stats: Row = {}
        for version in ("strict", "delivered", "business"):
            if any(type(r[version]) is not bool for r in trials):
                raise ValueError("缺少实际布尔结果")
            wins = Counter(r["case_id"] for r in trials if r[version])
            stats[version] = dict(
                passed=sum(wins.values()),
                covered=len(wins),
                stable=sum(w == 3 for w in wins.values()),
            )
            if version == "delivered":
                stats["wins"] = {k: wins[k] for k in sorted(cases)}
                stats["minimum_extra_passes"] = minimum_wins(list(stats["wins"].values()))
        summary[arm] = stats
    summary["stored_without_reply"] = sorted(
        [r["case_id"], r["repeat"]]
        for r in selected
        if r["arm"] == "on"
        and r["reason"] == "stored_without_reply"
        and r["business"]
        and not r["delivered"]
    )
    return summary


def local() -> Row:
    summaries: Row = {}
    snapshots = comparison_report()["trials"]
    seen: set[str] = set()
    for number, expected in TRANSCRIPTS_BY_BATCH.items():
        trials, digest = retired_outcomes(number)
        if digest != expected or (number == 338 and trials != snapshots):
            raise ValueError("脱敏归档和实际试次不一致")
        batch = summarize(trials)
        cases = set(batch["on"]["wins"])
        if cases & seen:
            raise ValueError("退役来源重复")
        seen.update(cases)
        summaries[str(number)] = batch
    prior = (EVIDENCE / "monthly" / "intent-delivery.json").read_bytes()
    if (
        sha256(prior).hexdigest()
        != "be508c61f4a4568f85aca3906d78a16ec99574358ff215eccc48a6b91fc451fe"
    ):
        raise ValueError("离线提案器证据已变化")
    intent = set(json.loads(prior)["gained"])
    hotel = {cid for batch in summaries.values() for cid, _ in batch["stored_without_reply"]}
    scope = set.union(intent, hotel)
    return dict(
        batches=summaries,
        observable_request_examples=sorted(intent),
        stored_without_reply_examples=sorted(hotel),
        opportunity_only={
            n: sorted(cid for cid, wins in v["on"]["wins"].items() if cid in scope and wins < 3)
            for n, v in summaries.items()
        },
        needed_for_30=list(requirements(30)),
        new_model_trials=0,
        new_model_rates=None,
        decision="offline_only",
        blocks=[
            "missing_original_tool_arguments",
            "insufficient_verified_coverage",
            "missing_pairs",
        ],
    )


def report(*, verify_local: bool) -> Row:
    raw = ARCHIVE.read_bytes()
    if (
        sha256(raw).hexdigest()
        != "15fc9769481a3facadbfec7164828fb7b197c83e4cbd587dd0d1fc170ea5970a"
    ):
        raise ValueError("交付缺口归档变更")
    saved: Row = json.loads(raw)
    if summarize(comparison_report()["trials"]) != saved["batches"]["338"]:
        raise ValueError("P-338 原始成绩不符")
    if verify_local and local() != saved:
        raise ValueError("复算不符")
    return saved
