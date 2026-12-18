"""行程/草稿的所有者过滤与不可变版本SQL；服务持有会话锁后执行写入。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.execution import STAGE_CALL, RunContext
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


STAGE_RECEIPT = "stage_receipt"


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
    await db.flush()
    # 每轮仅保留最后一次真实提交的引用。业务幂等键与回执关联键互不替代。
    observed = STAGE_CALL.get()
    if observed and observed[0] == context:
        await operations.record_receipt(
            db,
            context.session_id,
            STAGE_RECEIPT,
            str(context.run_id),
            {
                "draft_id": str(value.draft_id),
                "call_id": str(observed[1]),
                "started_at": observed[2].isoformat(),
            },
        )


async def save(db: AsyncSession, row: PlanRow, value: SavedPlan) -> None:
    db.add(
        PlanVersionRow(plan_id=row.id, version=value.version, payload=value.model_dump(mode="json"))
    )
    row.current_version = value.version
    await db.flush()
