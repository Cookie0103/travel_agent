"""临时评测库的初稿观察器。只把当次校验可见的输入交给回放，不读历史终态补证据。"""

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime

from backend.adapters.evaluation_faults import is_eval_database
from backend.domain.evidence import EvidenceRecord
from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal, ValidationReport
from backend.domain.plans import InitialStage, StageInput
from backend.domain.travel_request import TravelRequest
from backend.domain.validator import validate_itinerary
from backend.services.planning import ValidatedProposal, ValidationConditions
from backend.services.plans import PlanService
from eval.core.database import DatabaseEvaluation


@dataclass(frozen=True)
class StageState:
    request: TravelRequest
    proposal: ItineraryProposal
    records: tuple[EvidenceRecord, ...]
    conditions: ValidationConditions
    observed: datetime

    def replay(self) -> ValidationReport:
        """同一份请求、时钟、备选目录与天气。只使用这份提案当时引用的证据。"""
        ids = self.proposal.evidence_ids()
        if tuple(x.evidence_id for x in self.records) != ids:
            raise ValueError("校验引用不完整或重复")
        defaults = self.conditions.defaults
        return validate_itinerary(
            defaults.schedule(self.request),
            self.proposal,
            self.records,
            self.observed,
            transport_default=defaults.transport,
            place_catalog=self.conditions.place_catalog,
            weather=self.conditions.weather,
        )


@dataclass(frozen=True)
class CheckedStage:
    state: StageState
    report: ValidationReport

    def verify(self) -> ValidationReport:
        result = self.state.replay()
        if result != self.report:
            raise ValueError("原判与回放不一致")
        return result


@dataclass(frozen=True)
class StagePair:
    before: CheckedStage
    final: CheckedStage


def require_fixture(business: DatabaseEvaluation) -> None:
    if not is_eval_database(business.dsn()) or business.travel.live is not None:
        raise ValueError("只允许本机离线评测库")


async def capture(
    business: DatabaseEvaluation, context: RunContext, proposal: ItineraryProposal
) -> StagePair:
    """仅在本机离线评测暂存一次。首轮发生冲突时，内建修复可触发第二次校验。"""
    require_fixture(business)
    request = await business.travel.read_request(context)
    entered: list[ItineraryProposal] = []
    stages: list[CheckedStage] = []

    def capture_check(item: ValidatedProposal) -> None:
        now = datetime.now(UTC)
        if (
            item.context != context
            or item.limited_edit
            or now >= item.valid_until
            or item.proposal.expected_revision != request.revision
            or set(item.records) != set(item.proposal.evidence_ids())
        ):
            raise ValueError("校验不属于同版有效初稿")
        records = tuple(item.records[k] for k in item.proposal.evidence_ids())
        # 丢弃 RunContext，不记录用户原话、会话或工具日志，不让自动修复覆盖初始状态。
        state = deepcopy(StageState(request, item.proposal, records, item.conditions, now))
        stages.append(CheckedStage(state, item.report.model_copy(deep=True)))

    draft = await PlanService(business.travel).stage(
        context,
        StageInput(change=InitialStage(kind="initial", proposal=proposal)),
        before_validate=entered.append,
        on_validated=capture_check,
    )
    if (
        len(stages) not in (1, 2)
        or entered != [stages[0].state.proposal]
        or stages[-1].state.proposal != draft.content.proposal(draft.request_revision)
        or stages[-1].report != draft.validation
        or draft.request_revision != request.revision
    ):
        raise ValueError("暂存前后的校验回执缺失或错配")
    for stage in stages:
        stage.verify()
    return StagePair(stages[0], stages[-1])
