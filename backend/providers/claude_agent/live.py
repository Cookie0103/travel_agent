"""显式 live 的组合入口；复用已验证的请求预算、环境隔离和进程期限。"""

import json
import os
import subprocess
import time
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from typing import get_args

from backend.adapters.evaluation_faults import EvaluationFault, is_eval_database, validate_fault
from backend.adapters.evaluation_world import EvaluationWorld
from backend.adapters.tracing import cloud_exporter, trace_report
from backend.agent.persona import JudgeKind
from backend.agent.runtime import EventSink
from backend.domain.commerce_market import ScoringMarket
from backend.domain.execution import (
    UPSTREAM_REASON,
    RunContext,
    RuntimeEvent,
    error_code,
    event_metadata,
)
from backend.limits import LOCAL_MODEL, ProbeError, Provider, Settings
from backend.mcp.bridge import sdk_tool_name
from backend.profile import A7_LONG, current, planning_limits
from backend.providers.claude_agent import http as upstream
from backend.providers.claude_agent.admission import ForegroundSlots
from backend.providers.claude_agent.budget import Budget
from backend.providers.claude_agent.environment import find_cli, worker_environment
from backend.providers.claude_agent.evaluation import (
    EvaluationVariant,
    evaluation_definitions,
    judge_combo_invalid,
    validate_variant,
)
from backend.providers.claude_agent.events import EventReader
from backend.providers.claude_agent.feedback_receipts import FeedbackReceipts
from backend.providers.claude_agent.guard import Guard, serve
from backend.providers.claude_agent.http import forward_messages
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.paid_eval import active_paid_stage
from backend.providers.claude_agent.process import invoke_worker, run_process
from backend.providers.claude_agent.response import cache_totals
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import live_definitions, skill_definitions
from backend.tools.workflow import WorkflowName
from backend.trace_log import FILE_ENV, RUN_ENV, Tail, trace


def phase2_checkout_root(root: Path) -> Path:
    """同仓库的 linked worktree 共享原工作树里的阶段账本。"""
    if not (root / ".git").is_file():
        return root
    try:
        resolved = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            timeout=5,
            check=True,
        )
        common = Path(resolved.stdout.strip())
        if not common.is_absolute() or not common.is_dir():
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ProbeError("blocked", "无法定位共享阶段账本") from None
    return common.parent


def runtime_budget(root: Path, settings: Settings, *, phase2: bool = False) -> Budget:
    if settings.provider == "ollama":
        if phase2 and settings.model == LOCAL_MODEL:
            cache = phase2_checkout_root(root) / ".cache" / "model-budget"
            return Budget(
                cache / "phase2-ollama.jsonl",
                cache / "phase2-ollama-legacy.jsonl",
                settings.daily_limit,
                local=True,
            )
        raise ProbeError("blocked", "本地模型只允许第二阶段专用评测")
    if phase2 and (settings.provider, settings.model) != ("deepseek", "deepseek-flash"):
        raise ProbeError("blocked", "第二阶段付费评测只允许 deepseek-flash")
    cache = (phase2_checkout_root(root) if phase2 else root) / ".cache"
    ledger_name = "phase2-deepseek.jsonl" if phase2 else f"{settings.provider}.jsonl"
    return Budget(
        cache / "model-budget" / ledger_name,
        cache / "m02-protocol" / "ledger.jsonl",
        settings.daily_limit,
        settings.currency,
        phase2=phase2,
    )


def check_evaluation_size(root: Path, minimum_requests: int) -> None:
    runtime_budget(root, load_runtime_settings(os.environ)).check_minimum_requests(minimum_requests)


def prompt_snapshot_enabled(
    requested: bool, database_dsn: str | None, environ: Mapping[str, str]
) -> bool:
    """三道门同时满足才落盘system prompt：参数、环境变量、专用评测库。"""
    return (
        requested
        and environ.get("TRAVEL_EVAL_PROMPT_SNAPSHOT") == "1"
        and database_dsn is not None
        and is_eval_database(database_dsn)
    )


def run_live(
    prompt: str,
    context: RunContext,
    root: Path,
    *,
    trace_cloud: bool = False,
    database_dsn: str | None = None,
    emit: EventSink | None = None,
    cancelled: Event | None = None,
    workflow: WorkflowName | None = None,
    max_attempts: int | None = 4,
    supplier_url: str | None = None,
    persona_judge: bool = False,
    judge_kind: JudgeKind = "persona",
    evaluation_variant: EvaluationVariant = "full",
    provider: Provider | None = None,
    real_data: bool = False,
    foreground: ForegroundSlots | None = None,
    limit_tool_calls: bool = True,
    evaluation_fault: EvaluationFault | None = None,
    evaluation: Mapping[str, object] | None = None,
    trace_id: str | None = None,
    prompt_snapshot: bool = False,
    skill_config: SkillConfig | None = None,
    evaluation_world: EvaluationWorld | None = None,
    selection_market: ScoringMarket | None = None,
    private_workspace: Path | None = None,
) -> dict[str, object]:
    snapshot_enabled = prompt_snapshot_enabled(prompt_snapshot, database_dsn, os.environ)
    try:
        validate_fault(
            evaluation_fault,
            profile="eval",
            database_dsn=database_dsn or "",
            world=evaluation_world,
        )
        if evaluation_fault and (real_data or persona_judge):
            raise ValueError
    except ValueError:
        raise ProbeError(
            "validation", "故障评测需要专用本地评测库；不能混用生产/评审路径"
        ) from None
    phase2 = evaluation is not None and evaluation.get("suite") == "v3"
    if private_workspace is not None and (not phase2 or trace_cloud):
        raise ProbeError("blocked", "私有临时目录只用于无云跟踪的 v3 评测")
    v3_evaluation = (
        evaluation is not None
        and evaluation.get("suite") == "v3"
        and not real_data
        and not persona_judge
        and workflow is None
    )
    pause_trial = (
        phase2
        and real_data
        and private_workspace is not None
        and not trace_cloud
        and not persona_judge
        and workflow is None
        and evaluation_variant == "full"
        and skill_config is not None
        and (skill_config.only_pause() or skill_config.only_stream())
    )
    try:
        if skill_config is not None:
            skill_config.authorize(evaluation=v3_evaluation or pause_trial, dsn=database_dsn or "")
            if skill_config.variant != "full":
                evaluation_variant = skill_config.variant
        validate_variant(
            evaluation_variant,
            database=database_dsn is not None,
            workflow=workflow,
            judge=persona_judge,
        )
    except ValueError as error:
        raise ProbeError("validation", str(error)) from None
    attempt_limit = (
        planning_limits(automated=limit_tool_calls)
        if database_dsn and not persona_judge and workflow is None
        else current()
    ).max_attempts
    if (
        judge_kind not in get_args(JudgeKind.__value__)
        or judge_combo_invalid(
            judge_kind,
            persona_judge,
            database=bool(database_dsn),
            supplier=bool(supplier_url),
            workflow=workflow is not None,
        )
        or (max_attempts is None and attempt_limit is not None)
        or (max_attempts is not None and (type(max_attempts) is not int or max_attempts < 1))
        or (max_attempts is not None and attempt_limit is not None and max_attempts > attempt_limit)
        or (workflow is not None and database_dsn is None)
        or type(persona_judge) is not bool
    ):
        raise ProbeError("validation", f"对照需数据库工具；请求上限须为1至{attempt_limit}")
    local_evaluation = provider == "ollama"
    if not local_evaluation and current() is A7_LONG:
        raise ProbeError("blocked", "A7 长档仅用于 Ollama v3 评测")
    if local_evaluation and (
        not v3_evaluation or trace_cloud or not is_eval_database(database_dsn or "")
    ):
        raise ProbeError("blocked", "Ollama 仅允许无云跟踪、专用本地库的 v3 评测")
    exporter = cloud_exporter(os.environ) if trace_cloud else None
    model_env = {**os.environ, "LLM_PROVIDER": provider} if provider is not None else os.environ
    settings = (
        load_runtime_settings(model_env, local_evaluation=True)
        if local_evaluation
        else load_runtime_settings(model_env)
    )
    if persona_judge and settings.provider != "deepseek":
        raise ProbeError("blocked", "语气评审仅核验了DeepSeek固定温度线路")
    cache = private_workspace if private_workspace is not None else root / ".cache"
    directory = cache / "sessions" / str(context.user_id) / str(context.session_id)
    event_path = directory / f"events-{context.run_id}.jsonl"
    reader = EventReader(event_path, context, emit)
    # 子进程（worker/上游转发器）的TRACE写入此文件，父进程每0.2秒转印到自己的stdout。
    trace_path = directory / f"trace-{context.run_id}.jsonl"
    tail, run = Tail(trace_path), str(context.run_id)

    def drain() -> None:
        if private_workspace is None:
            tail.drain()
        reader.drain()

    definitions = (
        ()
        if persona_judge
        else evaluation_definitions(evaluation_variant, database=database_dsn is not None)
    )
    if real_data:
        definitions = live_definitions(definitions)
    if skill_config is not None and (
        skill_config.placement == "all_inline" or skill_config.allow_turn_pause
    ):
        definitions = skill_definitions(definitions, skill_config)
    budget = runtime_budget(root, settings, phase2=phase2)
    budget.check_authorization()
    cli = find_cli(os.environ)
    paid_stage = active_paid_stage.get() if phase2 and not local_evaluation else None
    # 线上记忆抽取与用户对话使用独立槽位；评测维持原串行运行契约。
    slot = (
        "memory.lock" if persona_judge and judge_kind == "memory" and not phase2 else "active.lock"
    )

    def forward(body: bytes) -> tuple[int, bytes]:
        token = upstream.run_trace.set((trace_path, run[:8]))
        try:
            return forward_messages(settings.provider, settings.api_key, body)
        finally:
            upstream.run_trace.reset(token)

    path = budget.path.parent / slot
    if foreground is not None:
        if not real_data or phase2 or persona_judge or database_dsn is None:
            raise ProbeError("blocked", "只有前台业务执行可使用已有准入")
        foreground.claim(context, path)
    with nullcontext() if foreground is not None else exclusive(path):
        if event_path.exists():
            raise ProbeError("conflict", "此run已有执行记录，不能自动重复付费执行")
        guard = Guard(
            settings,
            budget,
            forward,
            allowed_tools=frozenset(sdk_tool_name(d.name) for d in definitions),
            max_attempts=max_attempts,
        )
        if paid_stage is not None:
            guard.paid_stage = paid_stage
        if evaluation_world is not None:
            guard.evaluation_today = evaluation_world.today
            if v3_evaluation and settings.provider == "deepseek":
                # 每次独立试验由评测器新建用户和会话。仅在这个会话内跨话轮复用缓存。
                guard.cache_context = context
        if (
            v3_evaluation
            and skill_config is not None
            and (hints := skill_config.feedback_hints()) is not None
        ):
            guard.feedback_receipts = FeedbackReceipts(hints)
        guard.model_output = True
        guard.run = run[:8]
        if persona_judge:
            guard.temperature = 0
        with serve(guard) as endpoint:
            env = worker_environment(
                os.environ, directory, root, endpoint, guard.token, settings.model, live=real_data
            )
            env.update({FILE_ENV: str(trace_path), RUN_ENV: run[:8]})
            version = run_process([str(cli), "--version"], directory, env, timeout=10)
            if version.returncode:
                raise ProbeError("unavailable", "Claude CLI 版本检查失败")
            trace("worker_spawned", run, provider=settings.provider, real_data=real_data)
            worker_started = time.monotonic()
            report = invoke_worker(
                cli,
                directory,
                env,
                module="backend.providers.claude_agent.worker",
                payload={
                    "prompts": [prompt],
                    "user_id": str(context.user_id),
                    "session_id": str(context.session_id),
                    "run_id": str(context.run_id),
                    "database_dsn": database_dsn,
                    "supplier_url": None
                    if persona_judge or evaluation_variant == "no_tools"
                    else supplier_url or os.environ.get("MOCK_SUPPLIER_URL"),
                    "cli_version": version.stdout.split()[0],
                    "workflow": workflow,
                    "provider": settings.provider,
                    "persona_judge": persona_judge,
                    "judge_kind": judge_kind,
                    "evaluation_variant": evaluation_variant,
                    "v3_skill_evaluation": v3_evaluation,
                    "v3_pause_trial": pause_trial,
                    "skill_config": skill_config.model_dump(mode="json") if skill_config else {},
                    "real_data": real_data,
                    "limit_tool_calls": limit_tool_calls,
                    "evaluation_fault": evaluation_fault,
                    "selection_market": selection_market.model_dump(mode="json")
                    if selection_market
                    else None,
                    "evaluation_world": evaluation_world.model_dump(mode="json")
                    if evaluation_world
                    else None,
                    "prompt_snapshot": snapshot_enabled,
                },
                cancelled=cancelled,
                progress=drain,
            )
            if private_workspace is None:
                tail.drain()  # 超时/被杀时也要转印已写出的子进程TRACE
            cache_usage = cache_totals(guard.observations)
            trace(
                "worker_exited",
                run,
                status=report.get("status"),
                code=report.get("code"),
                reason=report.get("reason"),
                exit_code=report.get("exit_code"),
                elapsed_ms=round((time.monotonic() - worker_started) * 1000),
                http_attempts=guard.attempts,
                guard_failures=guard.failures,
                cache_hit_rate=cache_usage["cache_hit_rate"] if cache_usage else None,
            )
        count, charge, run_charge = budget.accounting()
        report.update(
            evaluation=dict(evaluation or {}),
            http_attempts=guard.attempts,
            requests=guard.observations,
            cache_usage=cache_usage,
            http_requests=guard.http_requests,
            http_retries=guard.http_retries,
            last_http_retries=guard.last_http_retries,
            grant_attempts=count,
            currency=settings.currency,
            grant_accounted=str(charge),
            run_accounted=str(run_charge),
            guard_failures=guard.failures,
            guard_failure_details=guard.failure_details,
        )
        if trace_id is not None:
            report["trace_id"] = trace_id
        if settings.currency == "CNY":
            report.update(grant_accounted_cny=str(charge), run_accounted_cny=str(run_charge))
        if guard.failures:
            if persona_judge and paid_stage is not None and guard.http_requests:
                last_request = guard.http_requests[-1]
                if guard.upstream_status is not None:
                    paid_stage.auxiliary_infra = f"auxiliary:upstream_http_{guard.upstream_status}"
                elif isinstance(error_kind := last_request.get("error_kind"), str):
                    paid_stage.auxiliary_infra = f"auxiliary:{error_kind}"
            report["status"] = "error"
            if "timeout" in guard.failures and report.get("code") != "cancelled":
                trace(
                    "timeout_fired",
                    run,
                    layer="upstream",
                    limit_s=current().upstream_timeout,
                    elapsed_ms=round((time.monotonic() - worker_started) * 1000),
                    guard_failures=guard.failures,
                )
                report.update(code="timeout", reason="upstream_timeout")
            elif guard.upstream_status is not None and report.get("code") != "cancelled":
                # 供应商HTTP错误(402/401/429/5xx…)：仅传状态码，UI据此显示固定说明。
                report.update(
                    reason=f"{UPSTREAM_REASON}{guard.upstream_status}",
                    upstream_http_status=guard.upstream_status,
                )
            elif "blocked" in guard.failures and report.get("code") not in {"cancelled", "timeout"}:
                report.update(code="blocked", reason=guard.stop_reason)
        if (
            report.get("status") == "success"
            and guard.observations
            and guard.observations[-1]["stop_reason"]
            not in {
                "end_turn",
                "stop_sequence",
            }
        ):
            # 旧 CLI 可能没有向 SDK 透出 stop_reason；费用仍按完整 usage 结算。
            trace("incomplete_output", run, stop_reason=guard.observations[-1]["stop_reason"])
            report.update(status="error", code="provider_error", reason="incomplete_output")
        # 先保存执行证据，即使随后进程在导出期间被终止也能恢复结果。
        stored = report_metadata_only(report) if real_data else report
        if real_data and event_path.exists():
            stored_events = stored.get("events", [])
            assert isinstance(stored_events, list)
            event_path.write_text(
                "".join(
                    json.dumps(event, ensure_ascii=False, default=str) + "\n"
                    for event in stored_events
                    if isinstance(event, dict)
                ),
                encoding="utf-8",
                newline="\n",
            )
        report_path = directory / "report.json"

        def save_report() -> None:
            """trace_report 会就地补写 trace 字段；每次保存都重新序列化当前 stored。"""
            report_path.write_text(
                json.dumps(stored, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
                newline="\n",
            )

        save_report()
        trace_report(stored, directory, exporter)
        save_report()
        if emit is not None:
            code = report.get("code")
            if report.get("status") == "success":
                emit(RuntimeEvent(context, "completed"))
            else:
                emit(
                    RuntimeEvent(
                        context,
                        "cancelled" if code == "cancelled" else "failed",
                        code=error_code(code),
                    )
                )
        return report


def report_metadata_only(report: dict[str, object]) -> dict[str, object]:
    from pydantic import TypeAdapter

    safe = dict(report)
    events = TypeAdapter(list[RuntimeEvent]).validate_python(report.get("events", []))
    safe["events"] = TypeAdapter(list[RuntimeEvent]).dump_python(
        [event_metadata(event) for event in events], mode="json"
    )
    results = report.get("results")
    if isinstance(results, list):
        safe["results"] = [
            {**result, "outcome": {**result["outcome"], "text": ""}}
            for result in results
            if isinstance(result, dict) and isinstance(result.get("outcome"), dict)
        ]
    return safe
