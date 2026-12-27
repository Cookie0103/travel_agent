"""绑定公开开发脚本及临时评测库。只导出合成证据、话轮序号和授权摘要。"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.adapters.evaluation_faults import is_eval_database
from backend.domain.execution import RunContext, RuntimeEvent
from backend.persistence.models import BusinessOperationRow
from backend.providers.claude_agent.budget import SAMPLE_BATCH, development_sample
from backend.services.common import transaction
from backend.services.decision_archive import DECISION_EVENT, Decision
from backend.services.planning import ValidationConditions
from eval.core.database import DatabaseEvaluation
from eval.v3.cases import ROOT, V3Case
from eval.v3.phase2_split import Split, frozen_cases
from eval.v3.stage_replay import CheckedStage, StageState

if TYPE_CHECKING:
    from eval.v3.run import TrialConfig

DIRECTORY = ROOT / ".cache/p359-sample"
IDS: dict[Split, tuple[str, ...]] = {
    "reflection": ("rf-main-01-a", "rf-com-01-b", "rf-res-01-b", "rf-rain-01-b"),
    "validation": ("va-main-01-b", "va-com-01-b", "va-res-01-a", "va-rain-01-b"),
}


def cases(split: Split) -> list[V3Case]:
    group = {c.case_id: c for c in frozen_cases(split)}
    selected = [group[k] for k in IDS[split]]
    if len({c.seed_id for c in selected}) != 4 or any(
        not c.seed_id
        or not c.requires_draft
        or "stage_plan_change" not in c.required_tools
        or c.fault
        or len(c.user_script) != 6
        for c in selected
    ):
        raise ValueError("采样来源或任务变化")
    return selected


def check_case(case: V3Case, repeat: int, cfg: TrialConfig) -> None:
    if (
        not development_sample()
        or cfg.meta.get("trial_group") != SAMPLE_BATCH
        or cfg.meta.get("run_name") != SAMPLE_BATCH
        or not cfg.skills.record_decisions
        or cfg.structured is not None
        or cfg.judge_call is not None
        or cfg.judge_check
        or not cfg.budget
        or not cfg.budget.phase2
        or cfg.budget.local
        or (cfg.directory / f"{case.case_id}.inputs").exists()
        or not cfg.paid_stage
        or cfg.paid_stage.stage != SAMPLE_BATCH
        or cfg.paid_stage.trials != 8
        or cfg.paid_stage.path != (DIRECTORY / "paid.jsonl").resolve()
        or repeat != 1
        or not cfg.live
        or cfg.judge
        or cfg.cloud
        or cfg.private_workspace
        or cfg.local_model
        or cfg.private_hotels
        or not any(cfg.directory == DIRECTORY / split and case in cases(split) for split in IDS)
    ):
        raise ValueError("仅允许已登记的开发采样")
    count, total = cfg.budget.totals()
    with (cfg.directory / f"{case.case_id}.started").open("x", encoding="utf-8") as file:
        json.dump(dict(count=count, total=str(total)), file)
        file.flush()
        os.fsync(file.fileno())


async def export_decisions(
    business: DatabaseEvaluation,
    sessions: Sequence[RunContext],
    runs: list[UUID],
    path: Path,
    events: dict[UUID, list[RuntimeEvent]],
) -> None:
    if not is_eval_database(business.dsn()) or path.exists():
        raise ValueError("拒绝重复或跨库采集")
    async with transaction(business.sessions.database) as db:
        records = list(
            await db.scalars(
                select(BusinessOperationRow.payload).where(
                    BusinessOperationRow.name == DECISION_EVENT,
                    BusinessOperationRow.session_id.in_([s.session_id for s in sessions]),
                )
            )
        )
    if any(not isinstance(r["input"], dict) for r in records):
        raise ValueError("决策记录损坏")
    ordered = sorted(
        (
            (runs.index(UUID(str(r["run"]))) + 1, dict(r["input"]))
            for r in records
            if isinstance(r["input"], dict)
        ),
        key=lambda pair: (pair[0], str(pair[1]["observed"])),
    )
    for turn, run in enumerate(runs, start=1):
        for tool in ("update_travel_request", "stage_plan_change"):
            finished = [
                e for e in events.get(run, []) if e.kind == "tool_finished" and e.tool_name == tool
            ]
            archived = sum(
                i == turn and (row.get("patch") is not None) == (tool == "update_travel_request")
                for i, row in ordered
            )
            if not sum(e.code is None for e in finished) <= archived <= len(finished):
                raise ValueError("工具回执和决策输入不一致")
    with path.open("x", encoding="utf-8") as f:
        for turn, payload in ordered:
            print(json.dumps([turn, payload], ensure_ascii=False), file=f)


def restore(decision: Decision, index: int = 0) -> CheckedStage:
    check = decision.checks[index]
    if (
        check.limited
        or check.observed >= check.expires
        or check.observed < decision.observed
        or check.proposal.expected_revision != decision.request.revision
        or any(r.data_mode != "synthetic" for r in check.records)
    ):
        raise ValueError("归档不属于同版有效的合成提案")
    weather = check.weather
    state = StageState(
        decision.request,
        check.proposal,
        check.records,
        ValidationConditions(
            check.defaults,
            check.catalog,
            None if weather is None else {(c, d): p for c, d, p in weather},
        ),
        check.observed,
    )
    replay = state.replay()
    if replay.model_dump(mode="json") != check.report.model_dump(mode="json"):
        raise ValueError("逐项校验或费用无法复现")
    return CheckedStage(state, replay)
