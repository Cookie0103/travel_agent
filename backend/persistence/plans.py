"""行程/草稿的所有者过滤与不可变版本SQL；服务持有会话锁后执行写入。"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import DateTime, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.execution import RunContext
from backend.domain.plans import PlanDraft, SavedPlan
from backend.persistence import operations
from backend.persistence.models import PlanDraftRow, PlanRow, PlanVersionRow


async def for_session(db: AsyncSession, context: RunContext) -> PlanRow | None:
    return await db.scalar(
        select(PlanRow).where(
            PlanRow.session_id == context.session_id, PlanRow.user_id == context.user_id
        )
    )


async def owned(db: AsyncSession, user_id: UUID, plan_id: UUID) -> PlanRow | None:
    return await db.scalar(select(PlanRow).where(PlanRow.id == plan_id, PlanRow.user_id == user_id))


async def draft(db: AsyncSession, user_id: UUID, draft_id: UUID) -> PlanDraftRow | None:
    return await db.scalar(
        select(PlanDraftRow).where(PlanDraftRow.id == draft_id, PlanDraftRow.user_id == user_id)
    )


def _draft_epoch(value: PlanDraft) -> str:
    return f"{value.plan_id}:{value.base_version}:{value.request_revision}"


async def successor(db: AsyncSession, context: RunContext, value: PlanDraft) -> UUID | None:
    selected = await operations.result(
        db, context.session_id, "edited_draft_head", _draft_epoch(value)
    )
    if selected is not None and selected["draft_id"] != str(value.draft_id):
        return UUID(str(selected["draft_id"]))
    return None


async def competing_preview(db: AsyncSession, context: RunContext, value: PlanDraft) -> bool:
    if await operations.result(db, context.session_id, "edited_draft_head", _draft_epoch(value)):
        return False  # current_draft 已将可写范围缩至唯一的后继草稿。
    return (
        await db.scalar(
            select(PlanDraftRow.id)
            .where(
                PlanDraftRow.plan_id == value.plan_id,
                PlanDraftRow.id != value.draft_id,
                PlanDraftRow.confirmed_version.is_(None),
                PlanDraftRow.payload["base_version"].as_integer() == value.base_version,
                PlanDraftRow.payload["request_revision"].as_integer() == value.request_revision,
                PlanDraftRow.payload["expires_at"].astext.cast(DateTime(timezone=True))
                > datetime.now(UTC),
            )
            .limit(1)
        )
        is not None
    )


async def latest_draft(
    db: AsyncSession,
    context: RunContext,
    *,
    expires_before: datetime | None = None,
    base_version: int | None = None,
) -> PlanDraftRow | None:
    expiration = PlanDraftRow.payload["expires_at"].astext
    statement = select(PlanDraftRow).where(
        PlanDraftRow.user_id == context.user_id,
        PlanDraftRow.session_id == context.session_id,
        PlanDraftRow.confirmed_version.is_(None),
    )
    if expires_before is not None:
        statement = statement.where(expiration.cast(DateTime(timezone=True)) < expires_before)
    if base_version is not None:
        statement = statement.where(
            PlanDraftRow.payload["base_version"].as_integer() == base_version
        )
    return await db.scalar(statement.order_by(expiration.desc(), PlanDraftRow.id).limit(1))


async def version(db: AsyncSession, row: PlanRow, number: int | None = None) -> SavedPlan | None:
    record = await db.get(
        PlanVersionRow, (row.id, row.current_version if number is None else number)
    )
    return SavedPlan.model_validate(record.payload) if record else None


async def add_draft(db: AsyncSession, context: RunContext, value: PlanDraft) -> None:
    db.add(
        PlanDraftRow(
            id=value.draft_id,
            plan_id=value.plan_id,
            user_id=context.user_id,
            session_id=context.session_id,
            confirmed_version=None,
            payload=value.model_dump(mode="json"),
        )
    )
    # 纯生成的备选草稿可同时预览。首次明确编辑后，只有该版本的后继草稿可以写入。
    epoch = _draft_epoch(value)
    head = await operations.result(db, context.session_id, "edited_draft_head", epoch)
    payload: dict[str, object] = {"draft_id": str(value.draft_id)}
    if head is not None:
        await operations.replace(db, context.session_id, "edited_draft_head", epoch, payload)
    elif value.source_draft_id is not None:
        operations.save(db, context.session_id, "edited_draft_head", epoch, payload)
    await db.flush()


async def save(db: AsyncSession, row: PlanRow, value: SavedPlan) -> None:
    db.add(
        PlanVersionRow(plan_id=row.id, version=value.version, payload=value.model_dump(mode="json"))
    )
    row.current_version = value.version
    await db.flush()
