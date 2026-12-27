"""只读已退役旅程。固定原系统、实际得分与假设能消除的阻塞。"""

import json
import re
from collections import Counter
from decimal import Decimal

from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from scripts.devtools.rsi_actions import TrialKey
from scripts.devtools.rsi_history import FIELDS, blockers, retired_cases
from scripts.devtools.rsi_pairs import BATCHES, EVIDENCE, Row, Wins, counts
from scripts.live.historical_report import summarize

ORIGINAL = "373df692fafca56271024961d5164862b2a3874f"
PUBLIC = {
    337: "e056ea6e36c94a37c220aa36e6c882497b9b490b5c083228daadd60e987afbed",
    338: "9e0a3bc87803c36ac20b1f7478be364b4ec8befd6cb62ccd24ea0bb29a3e4208",
    339: "9f71f191a28b5d5c15c24c3aaa1c3aaf1ed63b54444370a30e40452dd8283d45",
}
OTHER = EVIDENCE / "monthly/legacy-blockers.json"
OTHER_SHA = "5168cd22576ef4008e9eeb599c8e78c90a99a75942262771a38a4c488a866cb9"
JOURNEYS = 30
TARGET_PP = 7
type Sessions = dict[TrialKey, set[str]]


def stable_needed(n: int) -> int:
    if type(n) is not int or n <= 0:
        raise ValueError("没有可比较的旅程")
    return (65 * n + 99) // 100


def required(n: int) -> tuple[int, int]:
    """三次独立重复。只向上取整所需净增数。"""
    if n <= 0:
        raise ValueError("没有可比较的旅程")
    return (3 * n * TARGET_PP + 99) // 100, (n * TARGET_PP + 99) // 100


def joint_minimum(histogram: list[int]) -> int | None:
    """保住全部旧成功，先给零胜旅程补足首过，再按还差几场转稳排序。"""
    if len(histogram) != 4 or any(type(v) is not int or v < 0 for v in histogram):
        raise ValueError("无效的三次成功分布")
    n = sum(histogram)
    single, hits = required(n)
    zero, one, two, stable = histogram
    if zero < hits or stable == n:
        return None
    gaps = [1] * two + [2] * (one + hits) + [3] * (zero - hits)
    needed = max(1, stable_needed(n) - stable)
    return max(single, hits + sum(gaps[:needed]))


def delta(before: Wins, after: Wins) -> Row:
    if before.keys() != after.keys() or any(
        type(w) is not int or not 0 <= w <= 3 for arm in (before, after) for w in arm.values()
    ):
        raise ValueError("逐旅程三次试验不匹配")
    n = len(before)
    single, journeys_needed = required(n)
    net = sum(after.values()) - sum(before.values())
    gained = sorted(c for c in before if not before[c] and after[c])
    lost = sorted(c for c in before if before[c] and not after[c])
    fixed = sum(w == 3 for w in after.values()) - sum(w == 3 for w in before.values())
    return dict(
        journeys=n,
        pass_at_1_pp=100 * net / (3 * n),
        pass_at_3_pp=100 * (len(gained) - len(lost)) / n,
        gained_hits=gained,
        lost_hits=lost,
        pass_power_3_pp=100 * fixed / n,
        # P-351 的稳定性门槛保留复算。小样本不能通过新的正式样本量要求。
        meets_primary_threshold=n >= JOURNEYS
        and sum(w == 3 for w in after.values()) >= stable_needed(n),
        p355_meets_primary_threshold=n >= JOURNEYS
        and net >= single
        and len(gained) - len(lost) >= journeys_needed,
        meets_both=net >= single and fixed >= journeys_needed,
    )


def targets(before: Wins, after: Wins) -> Row:
    """只检查整数门槛。退役上界与正式复验共用，不能据此宣布真实增益。"""
    change = delta(before, after)
    n = len(before)
    original, candidate = counts(before), counts(after)
    single, hits = required(n)
    net = candidate["success"] - original["success"]
    added = len(change["gained_hits"]) - len(change["lost_hits"])
    stable = candidate["stable"]
    needed = max(original["stable"] + 1, stable_needed(n))
    return dict(
        journeys=n,
        net_sessions=net,
        net_hits=added,
        stable=stable,
        remaining=dict(
            pass_at_1=max(single - net, 0),
            pass_at_3=max(hits - added, 0),
            pass_power_3=max(needed - stable, 0),
        ),
        meets_counts=net >= single and added >= hits and stable >= needed,
    )


def family(reason: str) -> str:
    """同一失败的请求、草稿及校验器编号统一到字段，未知项原样保留。"""
    name = reason.replace("-", "_").removeprefix("req_")
    name = re.sub(r"^validator_(.+)_\d+$", r"\1", name)
    if re.fullmatch(r"activity_\d{8}", name):
        return "activity"
    return FIELDS.get(name, name)


def potential(failed: Sessions, fields: set[str]) -> Row:
    """只消除指定失败，其余原判固定。不得用此值替换实测。"""
    ids = {cid for cid, _ in failed}
    if not ids or failed.keys() != {(cid, i) for cid in ids for i in (1, 2, 3)}:
        raise ValueError("每条旅程必须有三次判分")
    passed = Counter(k[0] for k, v in failed.items() if not v)
    possible = sorted(k for k, v in failed.items() if v and all(family(x) in fields for x in v))
    extra = Counter(k[0] for k in possible)
    return dict(
        fields=sorted(fields),
        sessions=len(possible),
        attempts=possible,
        new_hits=sorted(extra.keys() - passed.keys()),
        new_stable=sorted(cid for cid in extra if extra[cid] + passed[cid] == 3),
    )


def legacy_failures(rows: list[Row], other: list[list[object]], wins: Wins) -> Sessions:
    """原公开记录没有工具、记忆和未完成等额外阻塞，按编号补回这一位。"""
    failed: Sessions = {}
    for r in rows:
        if r["arm"] != "legacy":
            continue
        k = r["case_id"], r["repeat"]
        if k in failed:
            raise ValueError("原系统旅程重复")
        reasons = {FIELDS.get(name, name) for name in r["failed_checks"]}
        if list(k) in other:
            reasons.add("other")
        if r["success"] is not (not reasons):
            raise ValueError("原系统阻塞与原判不一致")
        failed[k] = reasons
    if failed.keys() != {(c, i) for c in wins for i in (1, 2, 3)} or any(
        sum(not failed[c, i] for i in (1, 2, 3)) != wins[c] for c in wins
    ):
        raise ValueError("原系统逐题原判不完整")
    return failed


def observation(rows: list[Row]) -> Row:
    """只导出附加阻塞、终态缺少必去检查及未发起暂存的编号。"""
    raw = [r for r in rows if r["arm"] == "legacy"]
    return dict(
        other=sorted([r["case_id"], r["repeat"]] for r in raw if "other" in blockers(r)),
        absent_visit=sorted(
            [r["case_id"], r["repeat"]]
            for r in raw
            if r["draft_exists"]
            and any(
                c["id"] == "must_visit"
                and c["tier"] == "hard"
                and c["outcome"] == "unknown"
                and c["detail"] == "草稿中没有该项"
                for c in r["checks"]
            )
        ),
        no_stage=sorted(
            [r["case_id"], r["repeat"]]
            for r in raw
            if "stage_plan_change" not in r["tools"]["started"]
        ),
    )


def verify_blockers(
    number: int, digest: str, expected: Sessions, proof: Row, sources: dict[str, str | None]
) -> None:
    path = ROOT / f".cache/p{number}-paired/trials.jsonl"
    if file_hash(path) != digest:
        raise ValueError("原始记录摘要不符")
    rows = list(map(json.loads, path.read_bytes().splitlines()))
    actual = {(r["case_id"], r["repeat"]): blockers(r) for r in rows if r["arm"] == "legacy"}
    if any(r["seed_id"] != sources[r["case_id"]] for r in rows if r["arm"] == "legacy"):
        raise ValueError("原始来源与登记不符")
    if actual != expected or observation(rows) != proof:
        raise ValueError("原系统逐次阻塞与本机回执不一致")


def anchor(number: int, arms: dict[str, Row], rows: list[Row]) -> Row:
    """历史描述。新验收必须在同一批新旅程上重跑原系统。"""
    expected = {338: (36, 19, 7, 6), 339: (54, 31, 13, 7)}[number]
    result: Row = dict(revision=ORIGINAL, journeys=BATCHES[number][1])
    for name in ("legacy", "off", "on"):
        wins = arms[name]["wins"]
        scores = counts(wins)
        result[name] = dict(**scores, hits=len(wins) - scores["by_wins"][0])
    base = result["legacy"]
    if (base["sessions"], base["success"], base["hits"], base["stable"]) != expected:
        raise ValueError("原系统基准漂移")
    diffs = delta(arms["legacy"]["wins"], arms["on"]["wins"])
    paired = summarize([r for r in rows if r["arm"] != "off"], "success", ("legacy", "on"))
    diffs["interval_95_pp"] = {
        ("pass_at_1" if k == "single" else k): [
            100 * r["paired_delta_95"][q] for q in ("low", "high")
        ]
        for k, r in paired.items()
    }
    result["on_minus_legacy"] = diffs
    return result


def benchmark(reports: dict[str, Row], *, verify_local: bool, reference_batch: int = 339) -> Row:
    if reference_batch not in (338, 339):
        raise ValueError("未登记的历史参照")
    if file_hash(OTHER) != OTHER_SHA:
        raise ValueError("原系统附加阻塞清单变化")
    records = json.loads(OTHER.read_bytes())
    absent: set[TrialKey] = set()
    no_stage: set[TrialKey] = set()
    failures: Sessions = {}
    cost = Decimal(0)
    sessions = 0
    reference: Row = {}
    # 只从已封存且摘要相符的三批记录取得标识，不能由命令行传入新题。
    published: dict[int, Row] = {}
    for number, digest in PUBLIC.items():
        path = EVIDENCE / f"{BATCHES[number][0]}.json"
        if file_hash(path) != digest:
            raise ValueError("原系统公开判分变化")
        doc = json.loads(path.read_bytes())
        published[number] = doc
    ids = {
        r["case_id"] for doc in published.values() for r in doc["trials"] if r["arm"] == "legacy"
    }
    sources = {key: case.seed_id for key, case in retired_cases(ids).items()}
    if not all(sources.values()) or len(set(sources.values())) != sum(
        BATCHES[i][1] for i in PUBLIC
    ):
        raise ValueError("原系统来源重复或缺失")
    for number, doc in published.items():
        batch = reports[f"P-{number}"]
        arms = batch["arms"]
        if arms["legacy"]["revision"] != ORIGINAL or batch["source_sha256"] != doc["trials_sha256"]:
            raise ValueError("原系统版本或证据不匹配")
        rows = doc["trials"]
        proof = records[str(number)]
        absent.update((c, i) for c, i in proof["absent_visit"])
        no_stage.update((c, i) for c, i in proof["no_stage"])
        failed = legacy_failures(rows, proof["other"], arms["legacy"]["wins"])
        if failures.keys() & failed.keys():
            raise ValueError("重复旅程")
        if verify_local:
            verify_blockers(number, batch["source_sha256"], failed, proof, sources)
        failures.update(failed)
        if number == reference_batch:
            reference = anchor(number, arms, rows)
        sessions += len(rows)
        cost += sum(Decimal(r["cost_cny"]) for r in rows)
    fields = {"ages", "visit", "arrival_boundary", "departure_boundary"}
    dates = fields | {"start_date", "end_date", "trip_dates"}
    schedule = dates | {"draft_no_conflict", "draft_min_places", "activity", "opening_hours"}
    n = len(failures) // 3
    candidate = potential(failures, {"ages", "visit", "start_date", "end_date"})
    candidate["absent_visit"] = sorted(set(candidate["attempts"]) & absent)
    wider = potential(failures, schedule)
    wider["with_stage_call"] = len(set(wider["attempts"]) - no_stage)
    result: Row = {
        f"P-{reference_batch}": reference,
        "primary": ["pass_power_3"],
        "p355_secondary_targets": ["pass_at_1", "pass_at_3"],
        "stable_required_for_30": stable_needed(JOURNEYS),
        "p355_required_for_30": required(JOURNEYS),
        "retired": dict(
            journeys=n,
            sessions=len(failures),
            required=required(n),
            other=sum("other" in reasons for reasons in failures.values()),
            candidate=candidate,
            fields=potential(failures, fields),
            dates=potential(failures, dates),
            schedule=wider,
        ),
        "budget": dict(
            sessions=sessions,
            historical_cny=str(cost),
            projected_four_arms_cny=f"{cost * 4 * 3 * JOURNEYS / sessions:.2f}",
        ),
    }
    if reference_batch == 338:
        result["retired"]["missing"] = {
            cid: [i for i in (1, 2, 3) if failures[cid, i]] for cid in sorted(sources)
        }
    return result
