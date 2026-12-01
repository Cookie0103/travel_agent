"""只对注册反思题的原始观察进行离线计数与候选信号筛选。"""

import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from backend.domain.draft_feedback import FeedbackFrame, feedback_facts, minimum_place_gaps
from backend.domain.execution import RunContext
from backend.domain.plans import PlanContent, PlanDraft
from backend.domain.travel_request import TravelRequest
from backend.persistence.models import BusinessOperationRow, PlanDraftRow
from backend.services.common import transaction
from backend.services.draft_feedback import FEEDBACK_EVENT
from eval.core.database import DatabaseEvaluation
from eval.core.jsonl import read_jsonl
from eval.v3.phase2_split import split_identity


async def archive_frames(
    business: DatabaseEvaluation, sessions: Sequence[RunContext], target: Path
) -> None:
    async with transaction(business.sessions.database) as db:
        records = list(
            await db.scalars(
                select(BusinessOperationRow.payload).where(
                    BusinessOperationRow.session_id.in_([s.session_id for s in sessions]),
                    BusinessOperationRow.name == FEEDBACK_EVENT,
                )
            )
        )
        # 开场夹具可能已带草稿。保留草稿当时的校验，不能用终态条件倒推当时的选宿或过期。
        staged_ids = {
            entry["draft_id"]
            for record in records
            if isinstance(entry := record.get("staged"), dict)
        }
        drafts = await db.scalars(
            select(PlanDraftRow).where(
                PlanDraftRow.session_id.in_([session.session_id for session in sessions])
            )
        )
        for saved in drafts:
            if str(saved.id) in staged_ids:
                continue
            draft = PlanDraft.model_validate(saved.payload)
            frame = FeedbackFrame(
                checks=list(draft.validation.checks),
                item_labels={
                    f"item:{i}": f"{item.start.date()} {item.place_evidence_id}"
                    for i, item in enumerate(draft.content.items)
                },
            )
            records.append(
                {
                    "time": "",
                    "run_id": None,
                    "tool": "persisted_without_stage_event",
                    "staged": saved.payload,
                    "frame": frame.model_dump(mode="json"),
                }
            )
    target.parent.mkdir(exist_ok=True)
    records.sort(key=lambda record: str(record["time"]))
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)


def reflection_rows(directory: Path) -> list[dict[str, Any]]:
    manifest = json.loads((directory / "manifest.json").read_bytes())
    expected, _ = split_identity("reflection")
    if set(manifest["cases"]) != expected or manifest.get("repeat") != 2:
        raise ValueError("需要完整的冻结反思题两遍清单")
    if not manifest.get("skills", {}).get("record_reflection"):
        raise ValueError("反思基线缺工具调用时的草稿归档配置")
    records = read_jsonl(directory / "trials.jsonl")
    rows = {(r["case_id"], r["trial"]): r for r in records}
    if set(rows) != {(case, repeat) for case in expected for repeat in (1, 2)}:
        raise ValueError("反思题数量或遍次不符")
    return list(rows.values())


def check_outcomes(row: dict[str, Any]) -> dict[str, str]:
    # 自动校验的序号随条目位置改变，不是可冻结的题目检查 ID。
    # 与 score_trial 相同，显式硬检查的 unknown 也表示未通过；软项 unknown 不进入分母。
    return {
        c["id"]: "fail" if c["tier"] == "hard" and c["outcome"] != "pass" else c["outcome"]
        for c in row["checks"]
        if not c["id"].startswith("validator_")
    }


def archived_place_ids(frame: FeedbackFrame, content: PlanContent) -> dict[UUID, str]:
    """旧反思帧在每项时刻后记录合成目录的地点名或实体 ID，同地点重新检索可产生新证据号。"""
    identities = {}
    for index, item in enumerate(content.items):
        label = frame.item_labels[f"item:{index}"]
        prefix = item.start.strftime("%Y-%m-%d %H:%M ")
        if not label.startswith(prefix):
            raise ValueError("暂存项与归档地点标签不匹配")
        identities[item.place_evidence_id] = label[len(prefix) :]
    return identities


def screen(directory: Path) -> dict[str, Any]:
    rows = reflection_rows(directory)
    failures = Counter(
        key for r in rows for key, status in check_outcomes(r).items() if status == "fail"
    )
    by_check: dict[str, Any] = {}
    trials = []
    eligible = {key for key, count in failures.items() if count >= 8}
    for r in rows:
        filename = directory / "feedback-frames" / f"{r['case_id']}-{r['trial']}.json"
        records = (
            []
            if r.get("infra_error") and not filename.exists()
            else json.loads(filename.read_bytes())
        )
        # 初始化草稿和随后的展示没有真实暂存动作。保留最后一份真正写入的草稿。
        final_stage = next(
            (
                event
                for event in reversed(records)
                if event["tool"] == "stage_plan_change" and isinstance(event["staged"], dict)
            ),
            None,
        )
        if final_stage is not None:
            frame = FeedbackFrame.model_validate(final_stage["frame"])
            # 首批反思归档尚无新字段，按暂存时的请求和实际写入的草稿复算。
            if "below_minimum" not in frame.model_fields_set and frame.current_scope:
                request = TravelRequest.model_validate(frame.current_scope)
                content = PlanContent.model_validate(final_stage["staged"]["content"])
                frame.below_minimum = minimum_place_gaps(
                    request.start_date,
                    request.end_date,
                    content.items,
                    archived_place_ids(frame, content),
                )
            last_facts = feedback_facts(frame)
            trials.append((check_outcomes(r), set(last_facts)))
    for check in sorted(eligible):
        counts: dict[str, Counter[str]] = defaultdict(Counter)
        totals: Counter[str] = Counter()
        for outcomes, signals in trials:
            status = outcomes.get(check)
            if status in {"pass", "fail"}:
                totals[status] += 1
                counts[status].update(signals)
        hits = sorted(counts["fail"].keys() | counts["pass"].keys())
        by_check[check] = {
            "failures": totals["fail"],
            "passes": totals["pass"],
            "signals": {
                signal: {
                    "failed_hits": counts["fail"][signal],
                    "passed_hits": counts["pass"][signal],
                    "accepted": bool(
                        totals["pass"]
                        and totals["fail"]
                        and 5 * counts["fail"][signal] >= 4 * totals["fail"]
                        and 10 * counts["pass"][signal] <= totals["pass"]
                    ),
                }
                for signal in hits
            },
        }
    return {"trials": len(rows), "failure_counts": dict(failures), "eligible": by_check}
