"""复核已结束的配对实验。只读脱敏证据，可选核对本地冻结记录。"""

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from eval.core.report import reliability
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from scripts.devtools.rsi_actions import from_logs, matched

type Row = dict[str, Any]
type Wins = dict[str, int]

EVIDENCE = ROOT / "docs/phase2/evidence"
# 登记的旅程数包含缺判分旅程。保持不同候选、来源与判据各自独立。
BATCHES = {
    335: ("history36", 36, ("pre-rsi", "current")),
    337: ("monthly/pilot12", 12, ("legacy", "off", "on")),
    338: ("monthly/handoff12", 12, ("legacy", "off", "on")),
    339: ("monthly/reliability18", 18, ("legacy", "off", "on")),
    340: ("monthly/party-pilot", 2, ("off", "on")),
    341: ("monthly/party-recheck", 2, ("off", "on")),
    343: ("monthly/quartet", 2, ("a", "b", "off", "on")),
    344: ("monthly/link", 3, ("off", "on")),
}


def validate(rows: list[Row], arms: set[str], size: int, excluded: set[str]) -> None:
    keys = set()
    unknown = set()
    for r in rows:
        arm, cid, i = r["arm"], r["case_id"], r["repeat"]
        if (
            arm not in arms
            or not isinstance(cid, str)
            or not cid
            or type(i) is not int
            or not 1 <= i <= 3
        ):
            raise ValueError("无效组别、旅程或重复序号")
        keys.add((arm, cid, i))
        if r["success"] is None and r["first_pass"] is None and r.get("status") == "error":
            unknown.add(cid)
        elif (
            type(r["success"]) is not bool
            or type(r["first_pass"]) is not bool
            or (r["first_pass"] and not r["success"])
        ):
            raise ValueError("无效判分")
    if unknown != excluded:
        raise ValueError("缺判分旅程与冻结排除记录不一致")
    if (
        len({r["case_id"] for r in rows}) != size
        or len(keys) != size * 3 * len(arms)
        or len(keys) != len(rows)
    ):
        raise ValueError("缺失、重复或未配对试次")


def counts(wins: Wins) -> Row:
    n = len(wins)
    hist = Counter(wins.values())
    return dict(
        by_wins=[hist[i] for i in range(4)],
        sessions=3 * n,
        success=sum(wins.values()),
        stable=hist[3],
        pass_at_1=sum(wins.values()) / (3 * n),
        pass_power_3=hist[3] / n,
        pass_at_3=(n - hist[0]) / n,
    )


def compare(before: Wins, after: Wins) -> Row:
    """每次成对去掉一个旅程，给出差值范围，不当作置信区间。"""
    if before.keys() != after.keys() or len(before) < 2:
        raise ValueError("至少需要两个完整配对旅程")
    delta = [after[c] - before[c] for c in before]
    stable = [int(after[c] == 3) - int(before[c] == 3) for c in before]

    def span(values: list[int], scale: int) -> list[float]:
        total = sum(values)
        return [
            round(100 * (total - x) / ((len(values) - 1) * scale), 1)
            for x in (max(values), min(values))
        ]

    return dict(
        both_improved=sum(delta) > 0 and sum(stable) > 0,
        became_stable=sorted(c for c in before if before[c] < 3 and after[c] == 3),
        lost_stability=sorted(c for c in before if after[c] < 3 and before[c] == 3),
        pass_at_1_leave_one_out_pp=span(delta, 3),
        pass_power_3_leave_one_out_pp=span(stable, 1),
    )


def verify_source(path: Path, digest: str, rows: list[Row]) -> None:
    if file_hash(path) != digest:
        raise ValueError("原始记录摘要不符")
    for line, public in zip(path.read_text(encoding="utf-8").splitlines(), rows, strict=True):
        raw = json.loads(line)
        for k in ("arm", "case_id", "repeat", "success", "first_pass"):
            if type(raw[k]) is not type(public[k]) or raw[k] != public[k]:
                raise ValueError("脱敏记录与原始试次不符")
        if "turn_s" in public and public["turn_s"] != [
            t["latency_s"] for t in raw.get("turns", [])
        ]:
            raise ValueError("单轮耗时与原始试次不符")


def audit(*, verify_local: bool = False) -> dict[str, Row]:
    result = {}
    proofs = json.loads((EVIDENCE / "monthly/paired-actions.json").read_text(encoding="utf-8"))
    sessions = json.loads((EVIDENCE / "monthly/sessions.json").read_text(encoding="utf-8"))
    for number, (name, size, arms) in BATCHES.items():
        doc = json.loads((EVIDENCE / f"{name}.json").read_text(encoding="utf-8"))
        excluded = set(doc.get("excluded_from_paired", []))
        reg = doc.get("registration", doc)
        rev = reg["revisions"]
        if set(rev) != set(arms) or ("off" in rev and rev["on"] != rev["off"]):
            raise ValueError("版本组别或同版开关不符")
        if "trials" in doc:
            rows = doc["trials"]
            digest = doc["trials_sha256"]
            published = doc["arms"]
        else:
            rows = doc["outcomes"] if "outcomes" in doc else proofs[f"P-{number}"]["outcomes"]
            digest = doc["assessment"]["source_sha256"]
            published = doc["assessment"]["arms"] | doc.get("historical_descriptive_only", {})
            if [[r["arm"], r["case_id"], r["repeat"]] for r in rows] != reg["schedule"]:
                raise ValueError("执行顺序与预登记不符")
        validate(rows, set(arms), size, excluded)
        if verify_local:
            verify_source(ROOT / f".cache/p{number}-paired/trials.jsonl", digest, rows)
        summary: dict[str, Row] = {}
        wins: dict[str, Wins] = {}
        for arm in arms:
            trials = [r for r in rows if r["arm"] == arm and r["case_id"] not in excluded]
            sequences: dict[str, list[int]] = {}
            for r in sorted(trials, key=lambda r: r["repeat"]):
                sequences.setdefault(r["case_id"], []).append(int(r["success"]))
            if "trials" in doc and sequences != {c: v[arm] for c, v in doc["outcomes"].items()}:
                raise ValueError("逐题顺序与冻结结果不符")
            wins[arm] = {c: sum(seq) for c, seq in sequences.items()}
            s = counts(wins[arm])
            # 用项目原有会话指标独立交叉检查，再对照当时发布的分数。
            metrics = reliability(
                [
                    dict(
                        case_id=r["case_id"],
                        repeat=r["repeat"],
                        status="passed" if r["success"] else "failed",
                    )
                    for r in trials
                ],
                3,
            )
            p = published[arm]
            observed = (s["pass_at_1"], s["pass_power_3"], s["pass_at_3"])
            if observed != (metrics["pass_at_1"], metrics["pass_power_k"], metrics["pass_at_k"]):
                raise ValueError("逐题计数与会话指标不符")
            single = p["pass_at_1"] if "pass_at_1" in p else p["passed_trials"] / p["trials"]
            if observed != (
                single,
                p["pass_power_3"],
                p.get("pass_at_3", p.get("pass_at_3_diagnostic")),
            ):
                raise ValueError("复算与已发布指标不符")
            summary[arm] = dict(s, revision=rev[arm], wins=wins[arm])
        target = arms[-1]
        design = {}
        if "registration" in doc:
            design = dict(
                population=reg["population"],
                prospectively_selected=doc["assessment"]["prospectively_selected"],
            )
        if "off" in arms:
            report = (
                doc["assessment"] if "registration" in doc else sessions["cohorts"][doc["protocol"]]
            )
            proof = proofs[f"P-{number}"]
            versions = reg["versions"]["on"]
            if report["source_sha256"] != digest:
                raise ValueError("汇总与试次来源不一致")
            if verify_local and from_logs(ROOT / ".cache", number, versions, digest) != proof:
                raise ValueError("公开执行记录与本机日志不符")
            changed = {k: v for k, v in versions.items() if reg["versions"]["off"].get(k) != v}
            design["actions"] = matched(rows, proof, report, changed)
        result[f"P-{number}"] = dict(
            **design,
            logged=len(rows),
            excluded=sorted(excluded),
            source_sha256=digest,
            arms=summary,
            target=target,
            comparisons={
                arm: dict(
                    kind="same_revision_ablation"
                    if arm == "off"
                    else "historical_descriptive_only",
                    **compare(wins[arm], wins[target]),
                )
                for arm in arms[:-1]
            },
        )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-local", action="store_true", help="同时核验本地冻结记录")
    print(json.dumps(audit(verify_local=parser.parse_args().verify_local), indent=2))
