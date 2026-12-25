"""P-335 唯一一次判分中断。已付费且缺终态的试次只写事故凭证，不补考、不推断成败。"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.providers.claude_agent.budget import Budget, _charges
from eval.v3.business_report import review_ordered, schedule
from eval.v3.business_suite import file_hash
from eval.v3.historical import ARMS, REVISIONS, draw
from eval.v3.score import SCORING_VERSION

type Row = dict[str, Any]
INDEX = 92
REGISTRATION = "210a33f840664bca9a3d6bafe73ed8d008c53094a3483656f089c48a0a89affc"
PREFIX = "ede370eb5377907352c2f9e582c0d36c43fbdad22888d631f147f7532bf7bafd"
ERROR_SPAN = "8411fe203496631aade504db5d07467118cd6248082f5ffff47db5d05599d898"
ERROR = "'PlanItem' object has no attribute 'interest_citations'"
PATCHED = "1986f90cd1ce629d94b86ab3b51f33baf4103ded4df40dd7659831818486e5f1"


def verify_costs(rows: list[Row], start: list[Any], budget: Budget) -> str:
    items = list(_charges(budget.entries(), phase2=True).values())
    offset = int(start[0])
    original = Decimal(start[1])
    if (
        offset < 0
        or offset > len(items)
        or sum((v for _, v in items[:offset]), Decimal(0)) != original
    ):
        raise ValueError("起始账本不符")
    total = original
    for row in rows:
        n = row["requests"]
        costs = items[offset : offset + n]
        total += sum((v for _, v in costs), Decimal(0))
        if len(costs) != n or total != Decimal(row["ledger_after"]):
            raise ValueError("试次与账本不符")
        offset += n
    return str(total - original)


def receipt(directory: Path) -> Row:
    arm, cid, repeat = ARMS[0], "biz-edit-017", 2
    source = directory / arm / f"{cid}-{repeat}-root.jsonl"
    with (directory / "trials.jsonl").open("rb") as stream:
        prefix = b"".join(stream.readline() for _ in range(INDEX))
    if (
        file_hash(directory / "manifest.json") != REGISTRATION
        or hashlib.sha256(prefix).hexdigest() != PREFIX
        or file_hash(source) != ERROR_SPAN
    ):
        raise ValueError("非原始中断批次")
    root = json.loads(source.read_bytes())
    (event,) = root["events"]
    meta = root["attributes"]
    if (
        root["status"]["status_code"] != "ERROR"
        or event["attributes"]["exception.message"] != ERROR
        or (meta["eval_case_id"], meta["trial"], meta["langfuse.trace.metadata.git_sha"])
        != (cid, repeat, REVISIONS[arm])
    ):
        raise ValueError("缺判分中断凭证")
    return dict(
        arm=arm,
        case_id=cid,
        trial=repeat,
        repeat=repeat,
        trace_id=root["context"]["trace_id"].removeprefix("0x"),
        infra_error="scoring_schema_error",
        status="error",
        success=None,
        first_pass=None,
        requests=20,
        cost_cny="0.10955040",
        ledger_after="215.50102716",
    )


def review_history(
    directory: Path, rows: list[Row], start: list[Any], *, partial: bool = False
) -> bool:
    order = list(schedule(draw(), ARMS))
    if len(rows) <= INDEX or rows[INDEX]["status"] != "error":
        review_ordered(order, rows, start, SCORING_VERSION, partial=partial)
        return False
    # 只切开已知缺口。前后两段仍必须逐试次核对原定题号、版本、顺序和计费。
    marker = receipt(directory)
    arm, case, repeat = order[INDEX]
    if (
        rows[INDEX] != marker
        or (arm, case.case_id, repeat) != (marker["arm"], marker["case_id"], marker["trial"])
        or len({r["trace_id"] for r in rows}) != len(rows)
        or Decimal(rows[INDEX - 1]["ledger_after"]) + Decimal(marker["cost_cny"])
        != Decimal(marker["ledger_after"])
    ):
        raise ValueError("中断记录与批次不符")
    review_ordered(order[:INDEX], rows[:INDEX], start, SCORING_VERSION)
    review_ordered(
        order[INDEX + 1 :],
        rows[INDEX + 1 :],
        [0, marker["ledger_after"]],
        SCORING_VERSION,
        partial=partial,
    )
    return True
