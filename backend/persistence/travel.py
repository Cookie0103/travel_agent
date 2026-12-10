"""旅行条件与证据的SQL操作；会话行锁把版本更新和证据失效放在同一事务。"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.evidence import EvidenceKind, EvidenceRecord
from backend.domain.execution import RunContext
from backend.domain.hotel_details import HotelMetadata, StoredHotelDetails
from backend.domain.travel_request import TravelRequest, legacy_request
from backend.persistence.models import EvidenceRow, RunEventRow, TaskRunRow, TravelRequestRow
from backend.persistence.sessions import get_session


async def owned_request(db: AsyncSession, context: RunContext) -> TravelRequestRow | None:
    if await get_session(db, context.user_id, context.session_id, lock=True) is None:
        return None
    await db.execute(
        insert(TravelRequestRow)
        .values(session_id=context.session_id, revision=0, conditions={}, source_turn_id=None)
        .on_conflict_do_nothing(index_elements=[TravelRequestRow.session_id])
    )
    return await db.get(TravelRequestRow, context.session_id)


async def read_request(db: AsyncSession, context: RunContext) -> TravelRequestRow | None:
    """只读：不锁会话、不建行；会话存在但尚无条件行时返回未入库的空行。"""
    if await get_session(db, context.user_id, context.session_id) is None:
        return None
    return await db.get(TravelRequestRow, context.session_id) or TravelRequestRow(
        session_id=context.session_id, revision=0, conditions={}
    )


async def update_request(
    db: AsyncSession,
    row: TravelRequestRow,
    request: TravelRequest,
    invalidated: frozenset[str],
    source_turn_id: UUID,
) -> None:
    row.revision = request.revision
    row.conditions = {
        key: value for key, value in legacy_request(request).items() if key != "revision"
    }
    details = {
        **(row.request_details or {}),
        "hotel_search_location": request.hotel_search_location,
        "hotel_search_city": request.city if request.hotel_search_location else None,
        "hotel_search_revision": request.revision if request.hotel_search_location else None,
        "lodging_budget": request.lodging_budget.model_dump(mode="json")
        if request.lodging_budget is not None
        else None,
    }
    for name, value in (
        (
            "segments",
            [segment.model_dump(mode="json") for segment in request.segments]
            if request.segments is not None
            else None,
        ),
        ("lodging_budget_unlimited", request.lodging_budget_unlimited),
    ):
        # 不变量：旧单城市写入不增加空的新侧列字段；已写过的字段支持显式清除。
        if value or name in details:
            details[name] = value
    row.request_details = details
    row.source_turn_id = source_turn_id
    if invalidated:
        await db.execute(
            update(EvidenceRow)
            .where(EvidenceRow.session_id == row.session_id, EvidenceRow.kind.in_(invalidated))
            .values(invalidated=True)
        )


LEGACY_DETAIL_FIELDS = {"hotel_info_url", "plan_list_url", "reservation_url"}


def unset_new_fields(record: EvidenceRecord) -> set[str]:
    """T4.2之后新增的展示字段为空时不写入，旧读写者看到的侧列形状不变。"""
    details = record.display_details
    assert details is not None
    return {
        name
        for name in type(details).model_fields
        if name not in LEGACY_DETAIL_FIELDS and getattr(details, name) is None
    }


async def add_evidence(
    db: AsyncSession, context: RunContext, records: Sequence[EvidenceRecord]
) -> None:
    db.add_all(
        EvidenceRow(
            id=record.evidence_id,
            user_id=context.user_id,
            session_id=context.session_id,
            kind=record.kind,
            payload=record.model_dump(mode="json"),
            display_details=record.display_details.model_dump(
                mode="json", exclude=set(HotelMetadata.model_fields) | unset_new_fields(record)
            )
            if record.display_details is not None
            else None,
            hotel_metadata=record.display_details.model_dump(
                mode="json", include=set(HotelMetadata.model_fields)
            )
            if record.display_details is not None
            and any(
                getattr(record.display_details, name) is not None
                for name in HotelMetadata.model_fields
            )
            else None,
        )
        for record in records
    )
    await db.flush()


def evidence_from_row(row: EvidenceRow) -> EvidenceRecord:
    record = EvidenceRecord.model_validate(row.payload)
    if record.kind == "hotel_offer" and (
        row.display_details is not None or row.hotel_metadata is not None
    ):
        details = StoredHotelDetails.model_validate(row.display_details or {})
        if row.hotel_metadata is not None:
            metadata = HotelMetadata.model_validate(row.hotel_metadata)
            details = details.model_copy(update=metadata.model_dump())
        return record.model_copy(update={"display_details": details})
    return record


async def find_evidence(
    db: AsyncSession, context: RunContext, ids: Sequence[UUID]
) -> list[EvidenceRow]:
    rows = await db.scalars(
        select(EvidenceRow).where(
            EvidenceRow.id.in_(ids),
            EvidenceRow.user_id == context.user_id,
            EvidenceRow.session_id == context.session_id,
        )
    )
    return list(rows)


async def hotel_offer_elsewhere(db: AsyncSession, ids: Sequence[str]) -> bool:
    """仅用于TRACE诊断：这些ID是否属于其他会话/用户的报价；不返回任何内容。"""
    uuids = []
    for value in ids:
        try:
            uuids.append(UUID(value))
        except ValueError:
            continue
    found = await db.scalar(
        select(EvidenceRow.id)
        .where(
            EvidenceRow.kind == "hotel_offer",
            or_(EvidenceRow.id.in_(uuids), EvidenceRow.payload["entity_id"].as_string().in_(ids)),
        )
        .limit(1)
    )
    return found is not None


async def recent_evidence(db: AsyncSession, context: RunContext) -> list[EvidenceRow]:
    rows = await db.scalars(
        select(EvidenceRow)
        .where(
            EvidenceRow.user_id == context.user_id,
            EvidenceRow.session_id == context.session_id,
            EvidenceRow.invalidated.is_(False),
        )
        .order_by(EvidenceRow.payload["retrieved_at"].as_string().desc(), EvidenceRow.id)
        .limit(20)
    )
    return list(rows)


async def entity_evidence(
    db: AsyncSession, context: RunContext, kind: EvidenceKind, ids: Sequence[str]
) -> list[EvidenceRow]:
    rows = await db.scalars(
        select(EvidenceRow).where(
            EvidenceRow.user_id == context.user_id,
            EvidenceRow.session_id == context.session_id,
            EvidenceRow.kind == kind,
            EvidenceRow.payload["entity_id"].as_string().in_(ids),
        )
    )
    return list(rows)


async def displayed_hotel_rows(
    db: AsyncSession, context: RunContext, revision: int
) -> list[EvidenceRow]:
    """最近可操作的酒店比较卡上每份报价；限制到当前选择轮次之前、当前需求版本。"""
    data = RunEventRow.payload["presentation"]["data"]
    turn_time = (
        select(TaskRunRow.created_at)
        .where(TaskRunRow.id == context.run_id)
        .correlate(None)
        .scalar_subquery()
    )
    cards = await db.scalar(
        select(data["cards"])
        .join_from(RunEventRow, TaskRunRow, TaskRunRow.id == RunEventRow.run_id)
        .where(
            TaskRunRow.user_id == context.user_id,
            TaskRunRow.session_id == context.session_id,
            TaskRunRow.created_at <= turn_time,
            RunEventRow.payload["kind"].as_string() == "presentation",
            data["component"].as_string() == "hotel_comparison",
            or_(
                func.jsonb_array_length(data["cards"]) > 0,
                func.jsonb_array_length(data["segments"]) > 0,
            ),
        )
        .order_by(TaskRunRow.created_at.desc(), TaskRunRow.id.desc(), RunEventRow.sequence.desc())
        .limit(1)
    )
    if not isinstance(cards, list):
        return []
    ids = []
    for card in cards:
        if not isinstance(card, dict) or card.get("request_revision", revision) != revision:
            continue
        try:
            ids.append(UUID(str(card.get("evidence_id"))))
        except ValueError:
            continue
    if not ids:
        return []
    by_id = {
        r.id: r
        for r in await find_evidence(db, context, ids)
        if r.kind == "hotel_offer" and not r.invalidated
    }
    return [by_id[key] for key in dict.fromkeys(ids) if key in by_id]


async def hotel_offer_rows(db: AsyncSession, context: RunContext) -> list[EvidenceRow]:
    """本会话查到过的酒店报价(新到旧，有界)；聊天里按名字找候选用。"""
    rows = await db.scalars(
        select(EvidenceRow)
        .where(
            EvidenceRow.user_id == context.user_id,
            EvidenceRow.session_id == context.session_id,
            EvidenceRow.kind == "hotel_offer",
            EvidenceRow.invalidated.is_(False),
        )
        .order_by(EvidenceRow.payload["retrieved_at"].as_string().desc(), EvidenceRow.id)
        .limit(60)
    )
    return list(rows)
