"""用已退役批次的公开脚本步骤和脱敏工具回执，还原筛查输入。禁止读新题。"""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from eval.v3.business_report import failed_checks
from eval.v3.business_suite import LOCK, LOCK_SHA, file_hash, inputs
from eval.v3.cases import ROOT, V3Case
from eval.v3.session_acceptance import _finished
from eval.v3.user import DEFAULT_CARD_TEXT, DEFAULT_PICK_TEXT, TAIL_TEXT
from scripts.devtools.rsi_actions import ObservedTurn, Row, TrialKey, observed_turns
from scripts.devtools.rsi_pairs import BATCHES, EVIDENCE

PROOF = EVIDENCE / "monthly/request-turns.jsonl"
PROOF_SHA256 = "632bad309375e8b60c99ef8892c612d93cefefceef7efc36a34e3eb5796e4ecd"
UPDATE_DIGESTS = {
    337: "b28f690a5848a5376d348edcb7491f12f1b8ebb92915f2b8907fd9c0fd695de8",
    338: "5a4e3baf36311df390118533c3646bb01aa00008035b6be35ca7096aeec64201",
    339: "d52d95de584b633bebfe3d348ecc7c2bc2b404d640d2db50cf28797267a40ad2",
}

FIELDS = {
    "child-ages": "ages",
    "child_ages": "ages",
    "req-child-ages": "ages",
    "must_visit": "visit",
}


def blockers(row: Row) -> set[str]:
    """字段以外的错误不能靠补写消除，包括没有完整交付的会话。"""
    reasons = {FIELDS.get(c, c) for c in failed_checks(row)}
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


@dataclass(frozen=True)
class Session:
    key: TrialKey
    failed: set[str]
    turns: tuple[ObservedTurn, ...]
    absent_checks: tuple[str, ...] = ()


def script_inputs(case: V3Case) -> dict[str, str]:
    """只有原公开脚本与既有模拟器的固定动作可以导出索引。没有匹配时拒绝导出。"""
    texts = {
        "tail": TAIL_TEXT,
        "hotel": DEFAULT_PICK_TEXT + "（选定各段酒店）",
        "confirm": DEFAULT_CARD_TEXT + "（点击trip_ask卡：confirm）",
        "remember": DEFAULT_CARD_TEXT + "（点击memory_confirm卡：remember）",
        "reject": DEFAULT_CARD_TEXT + "（点击memory_confirm卡：reject）",
    }
    for i, step in enumerate(case.user_script, 1):
        if step.say:
            texts[str(i)] = step.say
            texts[f"{i}-skip"] = step.say + "（跳过住宿）"
    return texts


def local_records(root: Path, number: int, cases: dict[str, V3Case], digest: str) -> list[Row]:
    """用本地回执生成只包括步骤索引和工具状态的脱敏记录，供逐行核验。"""
    directory = root / f"p{number}-paired"
    trials = directory / "trials.jsonl"
    if file_hash(trials) != digest:
        raise ValueError("原始记录摘要不符")
    rows = [json.loads(s) for s in trials.read_text(encoding="utf-8").splitlines()]
    turns = observed_turns(directory, root / f"p{number}-live.log", rows)
    records = []
    for row in rows:
        if row["arm"] != "off":
            continue
        cid, repeat = row["case_id"], row["repeat"]
        if row["seed_id"] != cases[cid].seed_id:
            raise ValueError("来源与登记不符")
        ids = {v: k for k, v in script_inputs(cases[cid]).items()}
        messages = turns[cid, repeat]
        if any(t.text not in ids for t in messages):
            raise ValueError("无法匹配公开脚本，禁止导出原话")
        records.append(
            dict(
                batch=number,
                case_id=cid,
                repeat=repeat,
                failed=sorted(blockers(row)),
                absent_checks=sorted(
                    c["id"]
                    for c in row["checks"]
                    if row["draft_exists"]
                    and c["tier"] == "hard"
                    and c["outcome"] == "unknown"
                    and c["detail"] == "草稿中没有该项"
                ),
                turns=[[ids[t.text], *t.outcomes] for t in messages],
            )
        )
    return records


def retired_cases(ids: set[str]) -> dict[str, V3Case]:
    """先按已退役编号过滤冻结 JSONL，仅解析这 42 个脚本。"""
    if file_hash(LOCK) != LOCK_SHA:
        raise ValueError("业务题清单变化")
    files = json.loads(LOCK.read_bytes())["files"]
    allowed = tuple(b'{"case_id":"' + cid.encode() + b'"' for cid in ids)
    cases = {}
    for path in inputs(False):
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != files[path.name]:
            raise ValueError("冻结脚本变化")
        for line in raw.splitlines():
            if line.startswith(allowed):
                case = V3Case.model_validate_json(line)
                cases[case.case_id] = case
    if cases.keys() != ids:
        raise ValueError("退役脚本不完整")
    return cases


def check_results(records: list[Row], trials: list[Row]) -> None:
    """总数相同仍可能交换两次判分。逐次核对成功状态和原始失败项。"""
    source = {(t["case_id"], t["repeat"]): t for t in trials if t["arm"] == "off"}
    for r in records:
        t = source.pop((r["case_id"], r["repeat"]), None)
        if not t or t["success"] is not (not r["failed"]):
            raise ValueError("逐次判分不一致")
        if {FIELDS.get(c, c) for c in t["failed_checks"]} != set(r["failed"]) - {"other"}:
            raise ValueError("原始失败项不一致")
    if source:
        raise ValueError("缺少已登记试次")


def decode(
    records: list[Row], cases: dict[str, V3Case], number: int, wins: dict[str, int]
) -> list[Session]:
    # 同时核对 P-351 已封存的更新话轮摘要，不能靠重新生成脱敏文件改写历史。
    sessions = []
    updates: dict[TrialKey, list[str]] = {}
    passed = dict.fromkeys(wins, 0)
    for record in records:
        cid, i = record["case_id"], record["repeat"]
        if cid not in wins or type(i) is not int or i not in (1, 2, 3) or (cid, i) in updates:
            raise ValueError("试次与冻结批次不匹配")
        texts = script_inputs(cases[cid])
        turns = tuple(ObservedTurn(texts[step], tuple(events)) for step, *events in record["turns"])
        failed = set(record["failed"])
        passed[cid] += int(not failed)
        updates[cid, i] = [t.text for t in turns if t.invoked]
        absent = tuple(record["absent_checks"])
        if not {FIELDS.get(c, c) for c in absent} <= failed:
            raise ValueError("缺失的硬校验与原判不符")
        sessions.append(Session((cid, i), failed, turns, absent))
    digest = sha256(json.dumps(sorted(updates.items())).encode()).hexdigest()
    if digest != UPDATE_DIGESTS[number] or passed != wins:
        raise ValueError("关组话轮或原判与已封存摘要不一致")
    return sessions


def history(reports: dict[str, Row], *, verify_local: bool) -> Iterable[tuple[int, list[Session]]]:
    if file_hash(PROOF) != PROOF_SHA256:
        raise ValueError("脱敏回执与已登记版本不符")
    records = [json.loads(line) for line in PROOF.read_text(encoding="utf-8").splitlines()]
    retired = {cid for n in UPDATE_DIGESTS for cid in reports[f"P-{n}"]["arms"]["off"]["wins"]}
    cases = retired_cases(retired)
    sources = {c.seed_id for c in cases.values()}
    expected = sum(BATCHES[n][1] for n in UPDATE_DIGESTS)
    if not all(sources) or len(sources) != expected or len(records) != 3 * expected:
        raise ValueError("关组来源重复或缺失")
    for number in UPDATE_DIGESTS:
        batch = reports[f"P-{number}"]
        rows = [r for r in records if r["batch"] == number]
        published = json.loads((EVIDENCE / f"{BATCHES[number][0]}.json").read_bytes())
        check_results(rows, published["trials"])
        if verify_local and rows != local_records(
            ROOT / ".cache", number, cases, batch["source_sha256"]
        ):
            raise ValueError("脱敏回执与本机证据不符")
        yield number, decode(rows, cases, number, batch["arms"]["off"]["wins"])
