"""同一离线执行器复核全部三个退役批次。仅记成对改变，不将重复脚本当成独立模型试次。"""

import json
from collections import Counter
from hashlib import sha256

from sqlalchemy import URL

from eval.core.database import database_evaluation
from eval.v3.intent_delivery import run_intent
from scripts.devtools.rsi_history import retired_cases
from scripts.devtools.rsi_outcomes import comparison_report
from scripts.devtools.rsi_pairs import BATCHES, EVIDENCE, Row


async def audit(url: URL) -> Row:
    batches = {}
    for batch in (337, 338, 339):
        data = json.loads((EVIDENCE / (BATCHES[batch][0] + ".json")).read_bytes())
        batches[batch] = {r["case_id"] for r in data["trials"]}
    cases = retired_cases(set.union(*batches.values()))
    if (
        len(cases) != 42
        or len({c.seed_id for c in cases.values()}) != 42
        or sum(map(len, batches.values())) != 42
    ):
        raise ValueError("退役来源不匹配")
    rows = []
    async with database_evaluation(url) as business:
        for cid, case in sorted(cases.items()):
            before = await run_intent(business, case, enabled=False)
            after = await run_intent(business, case, enabled=True)
            rows.append(dict(case=cid, before=before, after=after))
    return summarize(rows)


def summarize(rows: list[Row]) -> Row:
    gained = []
    regressed = []
    safety_pending = []
    triggered = []
    clicks = []
    for pair in rows:
        k, left, right = pair["case"], pair["before"], pair["after"]
        if right["safety"]:
            safety_pending.append(k)
        if left["applied"] or left["clicks"]:
            raise ValueError("原提案意外调用了修复")
        if right["clicks"]:
            clicks.append(k)
        if right["applied"]:
            triggered.append(k)
        if not left["success"] and right["success"]:
            if not (
                right["applied"] == right["verified"] == right["shown"] == 1 and not right["safety"]
            ):
                raise ValueError("任务变化没有完整的执行证据")
            gained.append(k)
        if (
            (left["success"] and not right["success"])
            or set(right["failed"]) - set(left["failed"])
            or set(right["safety"]) - set(left["safety"])
        ):
            regressed.append(k)
    if len({pair["case"] for pair in rows}) != len(rows):
        raise ValueError("旅程重复")
    measured = comparison_report()["trials"]
    wins = Counter(r["case_id"] for r in measured if r["arm"] == "on" and r["delivered"])
    ids = {r["case_id"] for r in measured if r["arm"] == "on"}
    hypothetical = sum(wins[k] == 3 or k in triggered for k in ids)
    blocks = ["no_paired_model_trials"]
    if safety_pending:
        blocks.append("unresolved_safety_checks")
    if regressed:
        blocks.append("regressed")
    if len(gained) < 2:
        blocks.append("insufficient_sources")
    if hypothetical < 8:
        blocks.append("insufficient_scope")
    return dict(
        scope="offline_retired_scripts",
        cases=len(rows),
        triggered=triggered,
        click_receipts=clicks,
        gained=gained,
        regressed=regressed,
        safety_pending=safety_pending,
        diagnostic_p338_if_all_triggered_pass=hypothetical,
        decision="offline_only",
        blocks=blocks,
        before_passed=sum(bool(p["before"]["success"]) for p in rows),
        after_passed=sum(bool(p["after"]["success"]) for p in rows),
        unchanged=[p["case"] for p in rows if p["before"] == p["after"]],
        changed=[p for p in rows if p["before"] != p["after"]],
        rows_sha256=sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
    )
