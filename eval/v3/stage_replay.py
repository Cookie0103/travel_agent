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
from eval.v3.phase2_split import Split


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


async def visit_updates(
    business: DatabaseEvaluation, samples: list[tuple[str, int]]
) -> dict[str, object]:
    """真实话轮配两种显式标记的注入补丁。只验证更新、回读，不替历史补齐原值。"""
    from collections import Counter

    from backend.domain.travel_request import ConversationRequestPatch
    from backend.domain.visit_policy import recover
    from backend.tools.skill_config import SkillConfig
    from backend.tools.travel import TravelToolExecutor
    from eval.core.cases import Case
    from eval.evolve.visit_context import fit, propose
    from eval.evolve.visit_replay import DAY

    require_fixture(business)
    policy = fit()
    totals: Counter[str] = Counter()
    previous = business.travel.today
    business.travel.today = lambda: DAY
    try:
        for text, n in samples:
            for known in (False, True):
                context = await business.prepare(
                    Case(
                        case_id="retired-visit-input",
                        source="retired input",
                        adaptation="party patch only",
                        input=text,
                        initial_state={"request": {"adults": n} if known else {}},
                    )
                )
                current = await business.travel.read_request(context)
                trusted = await business.travel.trusted_user_text(context)
                original = ConversationRequestPatch.model_validate(
                    {"expected_revision": current.revision, "set": {"adults": n}}
                )
                proposal = propose(original, trusted, current, policy)
                checked, _ = recover(proposal, trusted, current, DAY, policy.program)
                tools = TravelToolExecutor(business.travel)
                tools.configure_skills(SkillConfig(), evaluation=True)
                result = await tools.execute(
                    context,
                    "update_travel_request",
                    checked.model_dump(mode="json", by_alias=True, exclude_unset=True),
                )
                after = await business.travel.read_request(context)
                if (
                    result.code
                    or after.adults != n
                    or after.revision
                    != current.revision + int(not known or bool(after.hard_constraints))
                    or after.hard_constraints != checked.set_fields.hard_constraints
                ):
                    raise ValueError("补写与业务回读不一致")
                case = "same_party" if known else "new_party"
                totals[case] += int(bool(after.hard_constraints))
                totals[case + "_changed_by_new_program"] += int(proposal != original)
    finally:
        business.travel.today = previous
    return dict(
        scope="injected_adults_only", pairs=len(samples), original_patch_available=False, **totals
    )


async def first_updates(business: DatabaseEvaluation, split: Split) -> dict[str, int]:
    """只复演开发脚本首轮的真实离线 actor，不补造更新。候选只观察，不改原工具输入。"""
    import asyncio
    from collections import Counter

    from backend.agent.fixture_runtime import FixtureRuntime
    from backend.domain.travel_request import ConversationRequestPatch
    from backend.tools.contracts import ToolResult
    from backend.tools.travel import TravelToolExecutor
    from eval.core.cases import Case
    from eval.evolve.visit_context import fit, propose
    from eval.evolve.visit_replay import DAY
    from eval.v3.phase2_split import frozen_cases

    require_fixture(business)
    policy = fit()
    counts: Counter[str] = Counter(
        cases=0, no_patch=0, submitted=0, accepted=0, rejected=0, changed_by_candidate=0
    )

    class Observer(TravelToolExecutor):
        async def execute(
            self, context: RunContext, name: str, arguments: dict[str, object]
        ) -> ToolResult:
            if name != "update_travel_request":
                return await super().execute(context, name, arguments)
            current = await self.travel.read_request(context)
            text = await self.travel.trusted_user_text(context)
            actor = ConversationRequestPatch.model_validate(arguments)
            if actor.expected_revision != current.revision or not text:
                raise ValueError("离线补丁缺少同版请求和授权原话")
            proposed = propose(actor, text, current, policy)
            counts["changed_by_candidate"] += int(proposed != actor)
            counts["submitted"] += 1
            result = await super().execute(context, name, arguments)
            after = await self.travel.read_request(context)
            if result.code and after != current:
                raise ValueError("原工具拒绝更新后状态改变")
            counts["rejected" if result.code else "accepted"] += 1
            counts["version_changed"] += int(after.revision != current.revision)
            return result

    previous = business.travel.today
    business.travel.today = lambda: DAY
    try:
        for script in frozen_cases(split):
            first = script.user_script[0]
            if not first.say or first.when:
                raise ValueError("初始输入必须是无条件的用户原话")
            request = script.setup.request if script.setup else None
            context = await business.prepare(
                Case(
                    case_id=script.case_id,
                    source=split,
                    adaptation="first request only",
                    input=first.say,
                    initial_state={
                        "request": request.model_dump(exclude_unset=True) if request else {}
                    },
                )
            )
            submitted = counts["submitted"]
            runtime = FixtureRuntime(Observer(business.travel))
            result = await runtime.execute(
                context, first.say, None, lambda e: None, asyncio.Event()
            )
            counts["cases"] += 1
            counts["actor_errors"] += int(result.code is not None)
            counts["no_patch"] += int(submitted == counts["submitted"])
    finally:
        business.travel.today = previous
    return dict(counts)
