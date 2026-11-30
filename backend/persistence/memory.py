"""事实的owner限定查询与兼容偏好投影；旧JSON不再参与读取。"""

import json
from collections.abc import Sequence
from typing import cast
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.preferences import PreferenceValues
from backend.domain.session_preferences import SessionDefaults
from backend.domain.travel_request import Transport, TravelRequest
from backend.persistence.models import MemoryFactRow


def bounded_snapshot(rows: Sequence[MemoryFactRow]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for row in rows:
        item = {"fact_id": str(row.id), "key": row.key, "value": row.value, "scope": row.scope}
        if len(result) == 30 or len(json.dumps([*result, item], ensure_ascii=False)) > 2000:
            break
        result.append(item)
    return result


async def active(
    db: AsyncSession, user_id: UUID, session_id: UUID | None = None
) -> list[MemoryFactRow]:
    scope = MemoryFactRow.scope == "long_term"
    if session_id is not None:
        scope = or_(
            scope, (MemoryFactRow.scope == "trip") & (MemoryFactRow.session_id == session_id)
        )
    return list(
        await db.scalars(
            select(MemoryFactRow)
            .where(MemoryFactRow.user_id == user_id, MemoryFactRow.status == "active", scope)
            .order_by(MemoryFactRow.ordinal, MemoryFactRow.created_at, MemoryFactRow.id)
        )
    )


async def session_defaults(
    db: AsyncSession, user_id: UUID, session_id: UUID | None, request: TravelRequest
) -> SessionDefaults:
    rows = await active(db, user_id, session_id)
    return SessionDefaults.resolve(
        request, ((row.key, row.value, row.scope) for row in rows if isinstance(row.value, str))
    )


async def transport_default(
    db: AsyncSession, user_id: UUID, session_id: UUID | None
) -> tuple[Transport, str] | None:
    defaults = await session_defaults(db, user_id, session_id, TravelRequest())
    entry = defaults.values.get("transport")
    return (cast(Transport, entry[0]), entry[1]) if entry else None


async def projection(db: AsyncSession, user_id: UUID) -> PreferenceValues:
    rows = await active(db, user_id)
    return PreferenceValues.model_validate(
        {
            "interests": [row.value for row in rows if row.key == "interest"],
            "soft_constraints": [row.value for row in rows if row.key == "avoid"],
            "transport": next(
                (row.value for row in reversed(rows) if row.key == "transport"), None
            ),
        }
    )


async def owned(
    db: AsyncSession, user_id: UUID, fact_id: UUID, *, lock: bool = False
) -> MemoryFactRow | None:
    statement = select(MemoryFactRow).where(
        MemoryFactRow.user_id == user_id, MemoryFactRow.id == fact_id
    )
    return await db.scalar(statement.with_for_update() if lock else statement)
