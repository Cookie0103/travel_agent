"""隔离工作进程的应用入口：同一个 Agent 可续接多轮，正式 CLI 首版只发一轮。"""

import asyncio
import importlib.metadata
import json
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from backend.adapters.evaluation_faults import EvaluationFault, is_eval_database, validate_fault
from backend.adapters.evaluation_world import EvaluationWorld
from backend.agent.persona import JudgeKind, evaluation_judge_prompt, travel_prompt
from backend.agent.runtime import Agent
from backend.domain.commerce_market import ScoringMarket
from backend.domain.execution import (
    RunContext,
    RunResult,
    RuntimeEvent,
    RuntimeIdentity,
    event_metadata,
)
from backend.limits import Provider
from backend.profile import current
from backend.providers.claude_agent.checkpoints import Checkpoints
from backend.providers.claude_agent.database_tools import DatabaseTools, database_tools
from backend.providers.claude_agent.evaluation import (
    EvaluationVariant,
    evaluation_definitions,
    judge_combo_invalid,
    skill_placement_prompt,
    validate_variant,
)
from backend.providers.claude_agent.events import save_event
from backend.providers.claude_agent.runtime import ClaudeRuntime, RuntimeConfig
from backend.services.common import ServiceError
from backend.tools.contracts import ToolDefinition, ToolExecutor, repair_rounds
from backend.tools.search import DEFINITIONS, SearchExecutor
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import live_definitions, repair_definitions, skill_definitions
from backend.tools.workflow import WorkflowName
from backend.trace_log import trace


def snapshot_prompt(
    payload: dict[str, object], context: RunContext, system: str, prefix: str = ""
) -> None:
    """评测专用：仅当父进程三道门放行时把模型可见上下文（system+本轮业务状态前置块）
    写入worker工作目录；不记录、不回传。文件名沿用system-prompt供评测读取。"""
    if payload.get("prompt_snapshot") is not True:
        return
    (Path.cwd() / f"system-prompt-{context.run_id}.txt").write_text(
        system + ("\n\n" + prefix if prefix else ""), encoding="utf-8"
    )


def state_reader(
    executor: DatabaseTools, *, include_preferences: bool = True
) -> Callable[[RunContext], Awaitable[str]]:
    """压缩后补回用的最新业务状态前置块；偏好消融变体同样不带偏好。"""

    async def read(context: RunContext) -> str:
        snapshot = await executor.context_snapshot(context, include_preferences=include_preferences)
        return snapshot[0]

    return read


async def run(payload: dict[str, object], cli: Path) -> dict[str, object]:
    prompts = payload.get("prompts")
    if (
        not isinstance(prompts, list)
        or not 1 <= len(prompts) <= 2
        or any(not isinstance(p, str) for p in prompts)
    ):
        return {"status": "error", "code": "validation"}
    context = RunContext(
        UUID(str(payload["user_id"])),
        UUID(str(payload["session_id"])),
        UUID(str(payload.get("run_id", uuid4()))),
    )
    identity = RuntimeIdentity(
        TypeAdapter(Provider).validate_python(payload.get("provider", "deepseek")),
        os.environ["ANTHROPIC_MODEL"],
        importlib.metadata.version("claude-agent-sdk"),
        str(payload["cli_version"]),
    )
    dsn = payload.get("database_dsn")
    workflow: WorkflowName | None = TypeAdapter(WorkflowName | None).validate_python(
        payload.get("workflow")
    )
    persona_judge = payload.get("persona_judge", False)
    v3_skills = (
        payload.get("v3_skill_evaluation") is True
        and payload.get("real_data") is not True
        and not persona_judge
        and workflow is None
    )
    if identity.provider == "ollama" and (
        not v3_skills or not isinstance(dsn, str) or not is_eval_database(dsn)
    ):
        return {"status": "error", "code": "validation"}
    try:
        skills = SkillConfig.model_validate(payload.get("skill_config", {}))
        pause_trial = (
            payload.get("v3_pause_trial") is True
            and payload.get("real_data") is True
            and not persona_judge
            and workflow is None
            and payload.get("evaluation_variant") == "full"
            and (skills.only_pause() or skills.only_stream())
        )
        skills.authorize(
            evaluation=v3_skills or pause_trial, dsn=dsn if isinstance(dsn, str) else ""
        )
        judge_kind: JudgeKind = TypeAdapter(JudgeKind).validate_python(
            payload.get("judge_kind", "persona")
        )
        variant: EvaluationVariant = TypeAdapter(EvaluationVariant).validate_python(
            payload.get("evaluation_variant", "full")
        )
        validate_variant(
            variant, database=isinstance(dsn, str), workflow=workflow, judge=bool(persona_judge)
        )
    except ValueError:
        return {"status": "error", "code": "validation"}
    # v3 多轮由外层逐轮调用，worker 在轮间恢复同一套评测参数和 SDK 引用。
    if len(prompts) != 1 and (variant != "full" or skills != SkillConfig()):
        return {"status": "error", "code": "validation"}
    # 子进程不可信输入仍重新验证组合规则；provider/单prompt边界是worker特有。
    if (
        judge_combo_invalid(
            judge_kind,
            bool(persona_judge),
            database=bool(dsn),
            supplier=bool(payload.get("supplier_url")),
            workflow=workflow is not None,
        )
        or type(persona_judge) is not bool
        or (persona_judge and (identity.provider != "deepseek" or len(prompts) != 1))
    ):
        return {"status": "error", "code": "validation"}
    if persona_judge:
        return await run_prompts(
            prompts,
            context,
            identity,
            cli,
            (),
            SearchExecutor(),
            evaluation_judge_prompt(judge_kind),
        )
    definitions = evaluation_definitions(variant, database=isinstance(dsn, str))
    real_data = payload.get("real_data") is True
    try:
        evaluation_fault: EvaluationFault | None = TypeAdapter(
            EvaluationFault | None
        ).validate_python(payload.get("evaluation_fault"))
        world: EvaluationWorld | None = TypeAdapter(EvaluationWorld | None).validate_python(
            payload.get("evaluation_world")
        )
        selection_market: ScoringMarket | None = TypeAdapter(ScoringMarket | None).validate_python(
            payload.get("selection_market")
        )
        if selection_market is not None and world is None:
            raise ValueError
        validate_fault(
            evaluation_fault,
            profile="eval",
            database_dsn=dsn if isinstance(dsn, str) else "",
            world=world,
        )
        if evaluation_fault and (real_data or persona_judge):
            raise ValueError
        if world is not None and len(prompts) != 1:
            raise ValueError
    except ValueError:
        return {"status": "error", "code": "validation"}
    if real_data:
        definitions = live_definitions(definitions)
    evaluation_today = world.today if world is not None else None
    calendar = (
        f"\n评测当前日期（日本时间）：{evaluation_today.isoformat()}。"
        "以该日期为基准解释未写年份的月日和相对日期，用户明确写出的年份照原文。"
        if evaluation_today is not None
        else ""
    )
    if variant == "no_tools":
        return await run_prompts(
            prompts,
            context,
            identity,
            cli,
            definitions,
            SearchExecutor(),
            travel_prompt()
            + calendar
            + "\n本次纯模型对照没有工具或外部事实，不能声称已查询/校验/保存/预订。",
            max_turns=12,
        )
    if isinstance(dsn, str):
        supplier_url = payload.get("supplier_url")
        async with database_tools(
            dsn,
            supplier_url if isinstance(supplier_url, str) else None,
            real_data=real_data,
            limit_tool_calls=payload.get("limit_tool_calls") is not False,
            v3_evaluation=v3_skills,
            evaluation_fault=evaluation_fault,
            evaluation_world=world,
            selection_market=selection_market,
        ) as executor:
            executor.executor.configure_skills(skills, evaluation=v3_skills or pause_trial)
            if variant == "no_repairs":
                executor.executor.max_validations = 1
            include_preferences = variant not in {"no_preferences", "baseline_b2"}
            snapshot, revision, preference_revision = await executor.context_snapshot(
                context, include_preferences=include_preferences
            )
            rounds = executor.executor.max_validations
            definitions = skill_definitions(repair_definitions(definitions, rounds), skills)
            if skills.only_stream():
                executor.enable_stream(
                    context,
                    skills.empty_after,
                    skills.date_terms,
                    shortcut=bool(skills.shortcut_sha256),
                    scoped_preview=skills.scoped_preview,
                    evidence_preview=skills.evidence_preview,
                    recheck=skills.recheck,
                    order_scope=skills.order_scope,
                )
            if skills.allow_turn_pause:
                executor.enable_consultation(
                    context, after_update=skills.pause_after_update, reminder=skills.pause_reminder
                )
            system = skill_placement_prompt(skills, rounds) + calendar + executor.guidance()
            if skills.dispatch:
                if executor.receipt_run == context:
                    from backend.tools.dispatch import RECEIPT

                    # 工具集保持一致，由 DatabaseTools._execute 检查执行权限。
                    system += "\n" + RECEIPT
                else:
                    system += (
                        "\n只处理本轮和仍获授权的待办。用户只选酒店不代表要求规划。"
                        "酒店工具回执带 presented 表示已经展示，直接等待选择，无需再展示。"
                        "出行信息已齐且待办允许搜索时直接查询。请用一两句说明已展示的结果和下一步，"
                        "勿复述整张表或行程。未完成的要求和风险必须明确说明。"
                    )
            if skills.variant == "no_skills":
                system = "\n".join(
                    line
                    for line in system.split("\n")
                    if not line.startswith(("低频场景先load_skill", "比较已查到的酒店"))
                )
            elif skills.disabled is not None:
                system += f"\n当前评测关闭 {skills.disabled}，本轮应用其余可用工具。"
            for name in skills.candidate_names():
                system += (
                    f"\n评测候选 Skill {name} 的适用情形为"
                    + skills.candidate_trigger(name)
                    + f"。相关时用 load_skill 读取 {name} 的完整说明。"
                )
            snapshot_prompt(payload, context, system, snapshot)
            return await run_prompts(
                prompts,
                context,
                identity,
                cli,
                definitions,
                executor,
                system,
                turn_prefix=snapshot,
                refresh_state=state_reader(executor, include_preferences=include_preferences),
                checkpoints=Checkpoints(Path.cwd())
                if (variant == "full" or skills.variant == "no_skills") and not real_data
                else None,
                revision=revision,
                preference_revision=preference_revision,
                workflow=workflow,
                disable_auto_compaction=variant in {"no_compaction", "baseline_b2"},
                payload=payload,
            )
    return await run_prompts(
        prompts, context, identity, cli, DEFINITIONS, SearchExecutor(), travel_prompt()
    )


async def run_prompts(
    prompts: list[object],
    context: RunContext,
    identity: RuntimeIdentity,
    cli: Path,
    definitions: tuple[ToolDefinition, ...],
    executor: ToolExecutor,
    system: str,
    *,
    turn_prefix: str = "",
    refresh_state: Callable[[RunContext], Awaitable[str]] | None = None,
    checkpoints: Checkpoints | None = None,
    revision: int = 0,
    preference_revision: int = 0,
    workflow: WorkflowName | None = None,
    max_turns: int | None = 6,
    disable_auto_compaction: bool = False,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    config = RuntimeConfig(
        identity,
        cli,
        Path.cwd(),
        system,
        turn_prefix=turn_prefix,
        refresh_state=refresh_state,
        workflow=workflow,
        max_turns=max_turns,
        disable_auto_compaction=disable_auto_compaction,
    )
    if isinstance(executor, DatabaseTools):
        # SDK 与数据库工具共用本次规划的次数配置，避免先被旧探针的轮数截断。
        config = replace(
            config,
            max_turns=executor.limits.max_turns,
            stop_check=executor.continuation_reason if workflow is None else None,
        )
        if executor.travel.live:
            config = replace(
                config, persist_session=False, timeout_seconds=current().worker_timeout
            )
    agent = Agent(ClaudeRuntime(config, definitions, executor))
    events: list[RuntimeEvent] = []

    def emit(event: RuntimeEvent) -> None:
        transient = isinstance(executor, DatabaseTools) and executor.travel.live is not None
        save_event(
            Path.cwd() / f"events-{event.context.run_id}.jsonl",
            event_metadata(event) if transient else event,
        )
        events.append(event)

    reference_id = None
    resumed = (
        checkpoints.load(context, identity, revision, preference_revision=preference_revision)
        if checkpoints
        else None
    )
    if resumed is not None:
        if isinstance(executor, DatabaseTools) and not await executor.checkpoint_allowed(
            context, resumed.context.run_id
        ):
            resumed = None
    if resumed is not None:
        agent.restore(resumed)
        reference_id = resumed.id
    if checkpoints:
        checkpoints.invalidate()
    results: list[dict[str, object]] = []
    for index, prompt in enumerate(prompts):
        assert isinstance(prompt, str)
        if index:
            context = replace(context, run_id=uuid4())
            if isinstance(executor, DatabaseTools):
                snapshot, current_revision, current_preferences = await executor.context_snapshot(
                    context
                )
                if (revision, preference_revision) != (current_revision, current_preferences):
                    reference_id = None
                revision, preference_revision = current_revision, current_preferences
                # 每个用户轮次重新注入事实并建立独立工具限额；SDK负责旧消息和压缩。
                # 事实只换用户消息前置块，system不随轮次变化。
                executor = DatabaseTools(
                    executor.loop,
                    executor.travel.database,
                    executor.supplier_url,
                    limit_tool_calls=(payload or {}).get("limit_tool_calls") is not False,
                    v3_evaluation=(payload or {}).get("v3_skill_evaluation") is True,
                )
                system = (
                    travel_prompt(repair_rounds(executor.executor.max_validations))
                    + executor.guidance()
                )
                snapshot_prompt(payload or {}, context, system, snapshot)
                agent.runtime = ClaudeRuntime(
                    replace(
                        config,
                        system_prompt=system,
                        turn_prefix=snapshot,
                        refresh_state=state_reader(executor),
                    ),
                    definitions,
                    executor,
                )
        result = await agent.run(context, prompt, emit, reference_id=reference_id)
        results.append(TypeAdapter(RunResult).dump_python(result, mode="json"))
        if result.outcome.code:
            return {
                "status": "error",
                "code": result.outcome.code,
                "reason": result.outcome.reason,
                "results": results,
                "events": TypeAdapter(list[RuntimeEvent]).dump_python(events, mode="json"),
                "identity": asdict(identity),
            }
        assert result.reference
        reference_id = result.reference.id
    persisted = False
    if checkpoints and result.reference:
        if not isinstance(executor, DatabaseTools) or await executor.revisions(context) == (
            revision,
            preference_revision,
        ):
            persisted = checkpoints.save(
                result.reference, revision, preference_revision=preference_revision
            )
    return {
        "status": "success",
        "results": results,
        "events": TypeAdapter(list[RuntimeEvent]).dump_python(events, mode="json"),
        "identity": asdict(identity),
        "resume_mode": "sdk" if resumed else "business_snapshot",
        "checkpoint_persisted": persisted,
    }


def main() -> None:
    trace("worker_start")
    try:
        value: object = json.loads(sys.stdin.read())
        if not isinstance(value, dict):
            raise ValueError("invalid input")
        result = asyncio.run(run({str(k): v for k, v in value.items()}, Path(sys.argv[1])))
    except ServiceError as error:
        result = {"status": "error", "code": error.code, "reason": "business_snapshot_unavailable"}
    except Exception:
        result = {"status": "error", "code": "provider_error", "reason": "worker_failure"}
    trace("worker_end", status=result.get("status"), code=result.get("code"))
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
