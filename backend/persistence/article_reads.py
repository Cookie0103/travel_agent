"""只保存公开攻略查询的摘要和证据引用。关联新消息不复制原提示或授予写入权限。"""

import hashlib
import json
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.catalog import ContentSearchInput
from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext
from backend.persistence import memory, operations, runs
from backend.persistence.catalog import catalog_stamp
from backend.persistence.models import BusinessOperationRow, PlanRow, TaskRunRow, UserRow

READ = "article_read_v1"


async def lookup(
    db: AsyncSession, context: RunContext, revision: int, arguments: ContentSearchInput | str
) -> tuple[str | None, tuple[UUID, ...]]:
    """只对未开始规划的任务提供目录续查。条件、偏好、遗忘或目录变化即未命中。"""
    sid = context.session_id
    link = (
        select(BusinessOperationRow.payload)
        .where(
            BusinessOperationRow.session_id == sid,
            BusinessOperationRow.name == operations.MESSAGE_OPTIONS,
            BusinessOperationRow.key == str(context.run_id),
        )
        .scalar_subquery()
    )
    state = (
        await db.execute(
            select(
                TaskRunRow.mode,
                UserRow.preference_revision,
                UserRow.memory_forgotten_at,
                link.label("resume"),
            )
            .join(UserRow, UserRow.id == TaskRunRow.user_id)
            .where(
                TaskRunRow.id == context.run_id,
                TaskRunRow.session_id == sid,
                TaskRunRow.user_id == context.user_id,
                TaskRunRow.status == "running",
                ~select(PlanRow.id).where(PlanRow.session_id == sid).exists(),
            )
        )
    ).one_or_none()
    if state is None:
        return None, ()
    params = (
        ("get_article", arguments)
        if isinstance(arguments, str)
        else ("search_content", arguments.model_dump(mode="json"))
    )
    facts = await memory.active(db, context.user_id, sid)
    canonical = json.dumps(
        [
            params,
            context.user_id,
            sid,
            revision,
            state.mode,
            state.preference_revision,
            state.memory_forgotten_at,
            [r.id for r in facts],
            await catalog_stamp(db),
        ],
        sort_keys=True,
        default=operations.serialize,
    )

    def key(run_id: UUID) -> str:
        return hashlib.sha256(run_id.bytes + canonical.encode()).hexdigest()

    current = key(context.run_id)
    if state.resume and (origin := state.resume.get("resume_run_id")):
        try:
            source = await runs.owned(db, context.user_id, UUID(str(origin)))
            if (
                source
                and source.session_id == sid
                and source.mode == state.mode
                and source.status == "partial"
            ):
                receipt = await operations.result(db, sid, READ, key(source.id))
                if (
                    receipt
                    and receipt.get("run_id") == str(source.id)
                    and isinstance(ids := receipt.get("ids"), list)
                    and 1 <= len(ids) <= 8
                ):
                    return current, tuple(UUID(str(v)) for v in ids)
        except (KeyError, ValueError):
            pass
    return current, ()


async def record(
    db: AsyncSession, context: RunContext, key: str, records: Sequence[EvidenceRecord]
) -> None:
    if not records or any(r.kind != "article" or r.data_mode != "snapshot" for r in records):
        return
    await operations.record_receipt(
        db,
        context.session_id,
        READ,
        key,
        {"run_id": str(context.run_id), "ids": [str(r.evidence_id) for r in records]},
    )
