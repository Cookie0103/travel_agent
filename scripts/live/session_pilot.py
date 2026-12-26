"""P-341 修复记忆调用后的单策略消融，只运行已登记的反思旅程。默认只输出设计。"""

import argparse
import json
import os
import subprocess
from decimal import Decimal
from typing import Any

from backend.adapters.external_api import CAP_NAMES
from backend.persistence.temporary import temporary_database
from backend.providers.claude_agent.budget import PARTY_CAP, PARTY_PILOT, Budget
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.party_recovery import omitted_party
from backend.tools.skill_config import SkillConfig
from eval.core.database import database_evaluation, selector_runner
from eval.core.guard import refuse_live_under_pytest
from eval.evolve.party import learn
from eval.v3.business_report import load_rows, read_traces, review_ordered, schedule
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT, V3Case
from eval.v3.phase2_split import frozen_cases
from eval.v3.run import (
    PROMPT_ENV,
    TrialConfig,
    _database_url,
    configure_profile,
    git_sha,
    require_snapshot_database,
    run_all,
)
from eval.v3.score import SCORING_VERSION
from eval.v3.session_acceptance import PROTOCOL
from scripts.live.edit_program import candidate
from scripts.live.historical_incident import verify_costs
from scripts.live.historical_report import interactions
from scripts.live.historical_snapshot import digest
from scripts.live.session_report import assess_logged
from scripts.live.triangle_report import compare_groups, events

type Row = dict[str, Any]
ARMS = ("off", "on")
DIRECTORY = ROOT / ".cache/p341-paired"
# P-340 原试次独立封存。修复后台记忆后只使用原三元专项剩余金额，不重置上限。
RECOVERY_START = Decimal("277.39135516")
IDS = ("rf-mem-01-a", "rf-mem-03-a")


def experiment() -> tuple[list[V3Case], dict[str, SkillConfig]]:
    by_id = {c.case_id: c for c in frozen_cases("reflection")}
    cases = [by_id[k] for k in IDS]
    actions = learn()
    policies = {
        arm: SkillConfig(edit_recovery=candidate(), party_actions=actions if arm == "on" else ())
        for arm in ARMS
    }
    for cfg in policies.values():
        cfg.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    if len({c.seed_id for c in cases}) != len(cases) or any(
        not c.seed_id or omitted_party(c.user_script[3].say or "", actions) != ("no_children", ())
        for c in cases
    ):
        raise ValueError("开发旅程或目标声明已改变")
    return cases, policies


def register(cases: list[V3Case], policies: dict[str, SkillConfig]) -> Row:
    return dict(
        protocol=PROTOCOL,
        batch=PARTY_PILOT,
        population="reflection",
        candidate="party",
        scoring_version=SCORING_VERSION,
        trees=digest(ROOT),
        revisions=dict.fromkeys(ARMS, git_sha()),
        versions={arm: p.versions() for arm, p in policies.items()},
        schedule=[[a, c.case_id, n] for a, c, n in schedule(cases, ARMS)],
        profile="human",
        model="deepseek-flash",
        output_max=32768,
        start_cny=str(RECOVERY_START),
        cap_cny=str(PARTY_CAP),
    )


def run_one_trial(case: V3Case, n: int, cfg: TrialConfig) -> tuple[list[Row], str | None]:
    base = _database_url()
    rows: list[Row] = []
    with temporary_database(base, "eval") as url, selector_runner() as runner:
        require_snapshot_database([case], cfg.live, url.render_as_string(hide_password=False))

        async def run_one() -> str | None:
            async with database_evaluation(url) as business:
                return await run_all(
                    business,
                    [case],
                    n,
                    cfg,
                    max_cny=None,
                    on_row=rows.append,
                    skip={(case.case_id, i) for i in range(1, n)},
                )

        stop = runner.run(run_one())
    return rows, stop


def require_memory(row: Row) -> None:
    if (
        row["memory_unavailable"]
        or not row["memory_responses"]
        or row["memory_expected"] != row["memory_responses"]
        or row["memory_requests"] < row["memory_responses"]
        or row["requests"] != row["memory_requests"] + row["party_observation"]["observed_requests"]
    ):
        raise ValueError("记忆抽取未完成或缺少计费证据，不接受结果")


def perform(cases: list[V3Case], policies: dict[str, SkillConfig], budget: Budget) -> None:
    registration = register(cases, policies)
    base = _database_url()
    if base.host != "127.0.0.1" or base.port != 57438:
        raise ValueError("仅供本机隔离评测")
    if subprocess.check_output(
        ["git", "status", "--porcelain", "--", "backend", "eval", "scripts", "data"], cwd=ROOT
    ).strip():
        raise ValueError("请先冻结评测代码")
    before, total = budget.totals()
    budget.check_authorization()
    daily = budget.daily_limit()
    if total != RECOVERY_START or not daily or daily > Decimal(60):
        raise ValueError("起始预算不符")
    DIRECTORY.mkdir(mode=0o700, exist_ok=False)
    for arm in ARMS:
        (DIRECTORY / arm).mkdir(mode=0o700)
    ledger = [before, str(total)]
    (DIRECTORY / "manifest.json").write_text(
        json.dumps(dict(registration, ledger=ledger)), encoding="utf-8"
    )
    with (DIRECTORY / "trials.jsonl").open("x", encoding="utf-8") as handle:
        for pos, (arm, case, n) in enumerate(schedule(cases, ARMS), 1):
            if (
                budget.totals() != (before, total)
                or total >= PARTY_CAP
                or digest(ROOT) != registration["trees"]
            ):
                raise ValueError("冻结版本或共享账本发生变化")
            meta = dict(
                git_sha=registration["revisions"][arm],
                run_name=f"{PARTY_PILOT}-{arm}",
                trial_group=PARTY_PILOT,
                profile="human",
                model_route="deepseek",
            )
            cfg = TrialConfig(True, False, DIRECTORY / arm, meta, budget, skills=policies[arm])
            rows, stop = run_one_trial(case, n, cfg)
            after, balance = budget.totals()
            if len(rows) != 1 or before == after or balance - total != Decimal(rows[0]["cost_cny"]):
                raise ValueError("试次或费用不一致")
            row = rows[0]
            row.update(arm=arm, requests=after - before, ledger_after=str(balance))
            print(json.dumps(row, default=str, ensure_ascii=False), file=handle, flush=True)
            os.fsync(handle.fileno())
            print(
                "TRIAL",
                pos,
                arm,
                case.case_id,
                n,
                row["status"],
                row["requests"],
                row["cost_cny"],
                flush=True,
            )
            require_memory(row)
            if stop or row.get("infra_error"):
                raise ValueError("发生设施异常或达到停止条件，不重试")
            before, total = after, balance


def analyze(budget: Budget) -> Row:
    manifest = json.loads((DIRECTORY / "manifest.json").read_bytes())
    ledger = manifest.pop("ledger")
    cases, policies = experiment()
    if manifest != register(cases, policies) or ledger[1] != str(RECOVERY_START):
        raise ValueError("请用原提交复核")
    rows = load_rows(DIRECTORY)
    review_ordered(list(schedule(cases, ARMS)), rows, ledger, SCORING_VERSION)
    for trial in rows:
        require_memory(trial)
    versions = manifest["versions"]["on"]
    log = DIRECTORY.with_name("p341-live.log")
    entries = budget.entries()
    count = sum(r["requests"] for r in rows)
    ids = [e.request_id for e in entries if e.kind == "attempt"][ledger[0] : ledger[0] + count]
    if len(ids) != count or set(ids) - {e.request_id for e in entries if e.kind == "settled"}:
        raise ValueError("试次尚未结算")
    report = dict(
        **manifest,
        ledger_cny=verify_costs(rows, ledger, budget),
        ledger_requests=count,
        trials_sha256=file_hash(DIRECTORY / "trials.jsonl"),
        receipts=read_traces(DIRECTORY, rows, manifest["revisions"]),
        incremental=compare_groups(rows, "off"),
        stages=events(log, rows, versions),
        edits=interactions(rows, log, versions["edit_recovery"], target="on"),
    )
    # 同一声明在同一次会话中可能重复。这里仅衡量明确声明出现的机会，不推断模型漏写。
    explicit = {}
    for arm in ARMS:
        group = [r for r in rows if r["arm"] == arm]
        explicit[arm] = dict(
            sessions_with_explicit_statement=sum(r["party_observation"]["declared"] for r in group),
            children_cards_after_declaration=sum(
                r["party_observation"]["children_cards_after_declaration"] for r in group
            ),
            explicit_and_preserved=sum(
                r["party_observation"]["declared"]
                and r["party_observation"]["final_no_children"] is True
                for r in group
            ),
            max_tokens_stops=sum(r["party_observation"]["max_tokens_stops"] for r in group),
            missing_stop_reason=sum(r["party_observation"]["missing_stop_reason"] for r in group),
            observed_requests=sum(r["party_observation"]["observed_requests"] for r in group),
            memory_expected=sum(r["memory_expected"] for r in group),
            memory_requests=sum(r["memory_requests"] for r in group),
            memory_max_tokens_stops=sum(r["memory_max_tokens_stops"] for r in group),
            memory_missing_stop_reason=sum(r["memory_missing_stop_reason"] for r in group),
            memory_responses=sum(r["memory_responses"] for r in group),
            memory_unavailable=sum(r["memory_unavailable"] for r in group),
            turns=sum(len(r["turns"]) for r in group),
            forms=sum(r["form_submissions"] for r in group),
            hotel_selected=sum(bool(r["selected_hotels"]) for r in group),
            drafts=sum(r["draft_exists"] for r in group),
        )
    if report["edits"]["events"]:
        raise ValueError("出现共享局改事件，须单独检查")
    report["eligible_opportunities"] = {
        "explicit_party_sessions": explicit["on"]["sessions_with_explicit_statement"]
    }
    return dict(
        registration=manifest,
        ledger_cny=report["ledger_cny"],
        ledger_requests=count,
        receipts=report["receipts"],
        delivery=explicit,
        assessment=assess_logged(DIRECTORY, cases, report, retrospective=False),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--report", action="store_true")
    args = parser.parse_args()
    if not args.live and not args.report:
        print(json.dumps(register(*experiment()), indent=2))
        return
    root = phase2_checkout_root(ROOT) / ".cache"
    if args.report:
        budget = Budget(
            root / "model-budget/phase2-deepseek.jsonl",
            root / "m02-protocol/ledger.jsonl",
            Decimal(0),
            phase2=True,
        )
        print(
            json.dumps(
                analyze(budget), ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2
            )
        )
        return
    refuse_live_under_pytest(True)
    configure_profile("human")
    os.environ[PROMPT_ENV] = "1"
    for key in CAP_NAMES.values():
        os.environ[key] = "0"
    if os.environ.setdefault("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(PARTY_CAP)) != str(PARTY_CAP):
        raise ValueError("外部额度不符")
    os.environ["TRAVEL_HISTORY_BATCH"] = PARTY_PILOT
    settings = load_runtime_settings(os.environ)
    budget = runtime_budget(ROOT, settings, phase2=True)
    with exclusive(root / "trip14/serial.lock"):
        perform(*experiment(), budget)


if __name__ == "__main__":
    main()
