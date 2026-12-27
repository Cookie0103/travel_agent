"""仅供本机合成评测。工具输入与校验记录暂存于同一临时库，不进入模型上下文。"""

import hashlib
from datetime import UTC, date, datetime
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict

from backend.adapters.evaluation_faults import is_eval_database
from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal, ValidationReport
from backend.domain.plans import InitialStage, StageInput
from backend.domain.session_preferences import SessionDefaults
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.persistence import operations, plans, travel
from backend.services.common import transaction
from backend.services.planning import ValidatedProposal
from backend.services.travel import TravelService

DECISION_EVENT = "evaluation_initial_input"


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal: ItineraryProposal
    records: tuple[EvidenceRecord, ...]
    defaults: SessionDefaults
    catalog: tuple[tuple[str, ...], ...]
    weather: tuple[tuple[str, date, int | None], ...] | None
    observed: AwareDatetime
    expires: AwareDatetime
    limited: bool
    report: ValidationReport


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observed: AwareDatetime
    request: TravelRequest
    utterance_sha256: str
    existing_plan: bool
    patch: ConversationRequestPatch | None = None
    original: ItineraryProposal | None = None
    available: tuple[EvidenceRecord, ...] = ()
    checks: list[Check] = []

    def checked(self, item: ValidatedProposal) -> None:
        conditions = item.conditions
        weather = conditions.weather
        records = tuple(item.records[k] for k in item.proposal.evidence_ids())
        if any(r.data_mode != "synthetic" for r in records):
            raise ValueError("采集仅限合成证据")
        self.checks.append(
            Check(
                proposal=item.proposal,
                records=records,
                defaults=conditions.defaults,
                catalog=conditions.place_catalog,
                weather=tuple((c, d, p) for (c, d), p in weather.items())
                if weather is not None
                else None,
                observed=datetime.now(UTC),
                expires=item.valid_until,
                limited=item.limited_edit,
                report=item.report,
            )
        )


def require_synthetic(service: TravelService) -> None:
    if (
        not is_eval_database(service.database.engine.url.render_as_string(hide_password=False))
        or not service.live
        or service.live.data_mode != "synthetic"
        or service.live.evaluation_today is None
    ):
        raise ValueError("只在合成评测的临时库采集")


async def before(
    service: TravelService, context: RunContext, actor: ConversationRequestPatch | StageInput
) -> Decision:
    require_synthetic(service)
    text = await service.trusted_user_text(context)
    request = await service.read_request(context)
    observed = datetime.now(UTC)
    available: list[EvidenceRecord] = []
    async with transaction(service.database) as db:
        existing = await plans.for_session(db, context) is not None
        if isinstance(actor, StageInput):
            # 仅保留同一会话里在行动前已经可见的地点和路段。不能补查或沿用过期引用。
            for row in await travel.recent_evidence(db, context):
                if row.kind not in ("place", "route"):
                    continue
                assert service.live is not None
                record = service.live.evidence.get(row.id) or travel.evidence_from_row(row)
                if (
                    record.evidence_id == row.id
                    and record.entity_id == row.payload.get("entity_id")
                    and record.data_mode == "synthetic"
                    and record.request_revision == request.revision
                    and record.status == "verified"
                    and record.applicable(request, observed)
                ):
                    available.append(record)
    return Decision(
        observed=observed,
        request=request,
        existing_plan=existing,
        utterance_sha256=hashlib.sha256(text.encode()).hexdigest(),
        patch=actor if isinstance(actor, ConversationRequestPatch) else None,
        original=actor.change.proposal
        if isinstance(actor, StageInput) and isinstance(actor.change, InitialStage)
        else None,
        available=tuple(available),
        checks=[],
    )


async def save(service: TravelService, context: RunContext, decision: Decision) -> None:
    require_synthetic(service)
    payload = decision.model_dump(mode="json", exclude={"patch"})
    if decision.patch is not None:
        payload["patch"] = decision.patch.model_dump(mode="json", by_alias=True, exclude_unset=True)
    async with transaction(service.database) as db:
        operations.save(
            db,
            context.session_id,
            DECISION_EVENT,
            uuid4().hex,
            {
                "run": str(context.run_id),
                "input": payload,
            },
        )
