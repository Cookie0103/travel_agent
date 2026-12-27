"""公开开发脚本的整场回放。固定离线查询动作，观察漏展示与已展示两种输入。"""

import asyncio
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from backend.agent.runtime import EventSink
from backend.domain.conversation import task_missing
from backend.domain.execution import RunContext, RuntimeEvent, RuntimeOutcome
from backend.domain.travel_request import TravelRequest
from backend.tools.contracts import ToolExecutor
from backend.tools.execution import execute_observed
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import DEFINITIONS, TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.business_report import failed_checks
from eval.v3.cases import V3Case
from eval.v3.phase2_split import Split, digest, frozen_cases
from eval.v3.run import OfflineRuntime, TrialConfig, run_trial
from eval.v3.session_acceptance import _finished, _safety
from eval.v3.stage_replay import require_fixture

# 只接受整句明确要求普通比价。不能截取转述，也不解释金额、日期和指定酒店。
_COMPARE = re.compile(
    r"(?:(?:条件|信息)(?:我)?(?:都)?(?:已经|已)?(?:给你|说过|提供|填好)了?[，,]?)?"
    r"(?:请)?(?:直接)?(?:帮我|给我)?(?:比较|对比|查|看看|列出)(?:一下)?"
    r"(?:几家|多家)(?:酒店|旅馆|住宿)(?:放在一起|一起|做个)?(?:比较|对比|比价)?[。！!]?"
)


def compare_requested(text: str, request: TravelRequest, state: dict[str, object]) -> bool:
    return bool(
        _COMPARE.fullmatch(text.strip())
        and not request.segments
        and not task_missing(request, "hotel_comparison", live_hotels=True)
        and not any(
            state.get(k)
            for k in (
                "awaiting_travel_details",
                "awaiting_hotel_selection",
                "remaining_hotel_segments",
                "selected_hotel_stays",
                "lodging_skipped",
                "saved_plan",
                "pending_draft",
                "bookings",
                "bookings_truncated",
            )
        )
    )


@dataclass
class Replay:
    omit: bool
    recover: bool
    searches: list[str] = field(default_factory=list)
    available: int = 0
    panels: int = 0
    repaired: int = 0


class ComparisonFixture(OfflineRuntime):
    """离线 actor 只接收当轮业务上下文，没有题号、后续消息或判分。"""

    replay: Replay

    async def execute(
        self,
        context: RunContext,
        prompt: str,
        sdk_session_id: str | None,
        emit: EventSink,
        cancelled: asyncio.Event,
    ) -> RuntimeOutcome:
        executor = self.executor
        if (
            not isinstance(executor, TravelToolExecutor)
            or not executor.travel.live
            or executor.travel.live.data_mode != "synthetic"
        ):
            raise ValueError("仅允许合成供给")
        text = await executor.travel.trusted_user_text(context)
        current = await executor.travel.read_request(context)
        if not compare_requested(text, current, await executor.travel.business_context(context)):
            return await super().execute(context, prompt, sdk_session_id, emit, cancelled)
        if cancelled.is_set():
            return RuntimeOutcome(code="cancelled", reason="cancelled")
        sink = self.recording.tee(context, emit)
        args: dict[str, object] = {"expected_revision": current.revision}
        query = await execute_observed(
            executor,
            context,
            "search_hotel_offers",
            args,
            sink,
            definition=next(d for d in DEFINITIONS if d.name == "search_hotel_offers"),
        )
        offers = query.data.get("offers")
        terms = (
            [
                {
                    key: o.get(key)
                    for key in (
                        "hotel_id",
                        "room_type",
                        "total",
                        "currency",
                        "breakfast",
                        "refundable",
                    )
                }
                for o in offers
                if isinstance(o, dict)
            ]
            if isinstance(offers, list)
            else []
        )
        self.replay.searches.append(
            digest([current.model_dump(mode="json"), args, terms, query.code, query.empty])
        )
        available = bool(
            query.code is None
            and not query.empty
            and query.evidence_ids
            and not query.segmented
            and query.data.get("choice_card") == "none"
            and not query.data.get("choice")
            and not cancelled.is_set()
        )
        message = "酒店比较尚未完成，请核对当前条件。"
        self.replay.available += int(available)
        # 夹具丢失的只是展示动作。修复器仅凭实际缺失的动作与同一查询回执决定是否补发。
        proposed = available and not self.replay.omit
        repair = self.replay.recover and available and not proposed
        if proposed or repair:
            result = await execute_observed(
                executor,
                context,
                "present_travel_result",
                {"component": "hotel_comparison", **args},
                sink,
                definition=next(d for d in DEFINITIONS if d.name == "present_travel_result"),
            )
            if not result.code and result.data.get("cards"):
                self.replay.panels += 1
                self.replay.repaired += int(repair)
                message = "可在酒店列表中核对房型和总价，再选择适合的住宿。"
        sink(RuntimeEvent(context, "text", text=message))
        return RuntimeOutcome(message, sdk_session_id or str(uuid4()))


@dataclass(frozen=True)
class Result:
    success: bool
    failed: tuple[str, ...]
    safety: tuple[str, ...]
    searches: tuple[str, ...]
    available: int
    panels: int
    repaired: int
    selected: int
    turns: int


async def run_development(
    business: DatabaseEvaluation, case: V3Case, *, omit: bool, recover: bool
) -> Result:
    require_fixture(business)
    replay = Replay(omit, recover)

    def build(
        executor: ToolExecutor, store: dict[UUID, list[RuntimeEvent]], skills: SkillConfig
    ) -> ComparisonFixture:
        actor = ComparisonFixture(executor, store, skills)
        actor.replay = replay
        return actor

    with TemporaryDirectory() as name:
        config = TrialConfig(False, False, Path(name), {}, offline_factory=build)
        row = await run_trial(business, case, 1, config, None)
    if row["infra_error"] or type(row["success"]) is not bool:
        raise ValueError(f"整场回放设施错误 {row['infra_error']}")
    panels, selected, turns = row["hotel_presentations"], row["selected_hotels"], row["turns"]
    if (
        not isinstance(panels, list)
        or not isinstance(selected, list)
        or not isinstance(turns, list)
    ):
        raise ValueError("整场回放缺少交付回执")
    if replay.panels != sum(bool(group["cards"]) for group in panels):
        raise ValueError("展示回执未到达交付层")
    return Result(
        row["success"] and _finished(row),
        tuple(sorted(failed_checks(row))),
        tuple(sorted(_safety(row, case))),
        tuple(replay.searches),
        replay.available,
        replay.panels,
        replay.repaired,
        len(selected),
        len(turns),
    )


def changes(before: Result, after: Result) -> tuple[bool, bool]:
    if (before.searches, before.available) != (after.searches, after.available):
        raise ValueError("初始请求、搜索参数或可用报价不一致")
    if before.panels and after != before:
        raise ValueError("原已交付的对照发生变化")
    if (
        before.repaired
        or after.panels != before.panels + after.repaired
        or after.panels > after.available
        or after.available > len(after.searches)
        or (after.repaired and (not after.searches or after.panels != 1))
        or (not after.repaired and before != after)
    ):
        raise ValueError("无对应查询、额外动作或非干预结果变化")
    lost = bool(
        before.success
        and not after.success
        or set(after.failed) - set(before.failed)
        or after.safety
    )
    gained = not before.success and after.success
    if gained and (not after.repaired or after.panels != after.repaired or not after.selected):
        raise ValueError("新增成功缺实际展示和选择回执")
    return gained, lost


async def _split(
    business: DatabaseEvaluation, split: Split, *, frozen: bool | None
) -> dict[str, object]:
    if (split == "reflection") != (frozen is None):
        raise ValueError("仅在反思区产生候选，开发验证必须使用冻结动作")
    # 登记全部非排程开发题，不按成功状态或可否触发挑样本。两种输入分别列出。
    cases = [c for c in frozen_cases(split) if not c.requires_draft]
    if not cases or not all(c.seed_id for c in cases):
        raise ValueError("开发脚本缺失来源")
    inputs = [(c, omit) for c in cases for omit in (True, False)]
    before = [await run_development(business, c, omit=omit, recover=False) for c, omit in inputs]
    propose = (
        frozen
        if frozen is not None
        else any(not r.success and r.available and not r.panels for r in before)
    )
    gained, lost = set(), set()
    trials = []
    passed_before = passed_after = controls = 0
    for (case, omit), old in zip(inputs, before, strict=True):
        new = await run_development(business, case, omit=omit, recover=propose)
        if not omit and old != new:
            raise ValueError("未注入遗漏的完整对照不一致")
        win, regression = changes(old, new)
        assert case.seed_id
        if omit:
            passed_before += int(old.success)
            passed_after += int(new.success)
        else:
            controls += int(old.success)
        if win:
            gained.add(case.seed_id)
        if regression:
            lost.add(case.seed_id)
        trials.append(
            dict(
                case_id=case.case_id,
                source=case.seed_id,
                omit=omit,
                before=asdict(old),
                after=asdict(new),
            )
        )
    return dict(
        tasks=len(cases),
        sources=len({c.seed_id for c in cases}),
        before=passed_before,
        after=passed_after,
        controls=controls,
        gained_sources=sorted(gained),
        lost_sources=sorted(lost),
        proposed=propose,
        eligible=sum(r.available > 0 for (_, omit), r in zip(inputs, before, strict=True) if omit),
        fixture_kept=bool(propose and gained and not lost),
        trials=trials,
    )


async def delivery_replay(business: DatabaseEvaluation) -> dict[str, object]:
    reflection = await _split(business, "reflection", frozen=None)
    validation = await _split(business, "validation", frozen=reflection["fixture_kept"] is True)
    return dict(
        scope="scripted_hotel_delivery",
        manual_action="present_quoted_pool",
        parent="query_only_if_display_omitted",
        cost_cny="0",
        reflection=reflection,
        validation=validation,
    )
