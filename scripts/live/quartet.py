"""P-343 同一批开发旅程的历史基线与同版本消融。默认只预览，不调用模型。"""

import argparse
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.adapters.external_api import CAP_NAMES
from backend.providers.claude_agent.budget import QUARTET_BATCH, QUARTET_CAP, QUARTET_START, Budget
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from eval.core.guard import refuse_live_under_pytest
from eval.grading.claims import CARD_RECEIPT_VERSION
from eval.v3.business_report import load_rows, read_traces, review_ordered
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from eval.v3.run import _database_url, configure_profile, git_sha
from eval.v3.score import SCORING_VERSION
from eval.v3.session_acceptance import PROTOCOL, _profile, screen
from scripts.live.historical_incident import verify_costs
from scripts.live.historical_snapshot import digest
from scripts.live.quartet_bridge import HISTORIES, prepare_history
from scripts.live.quartet_worker import config, schedule, tasks
from scripts.live.session_pilot import require_memory
from scripts.live.session_report import verified_actions
from scripts.live.triangle_report import compare_groups, events

type Row = dict[str, Any]
DIRECTORY = ROOT / ".cache/p343-paired"


def work(arm: str) -> Path:
    return DIRECTORY.with_name(f"p343-{arm}") if arm in HISTORIES else ROOT


def prepared_digest(arm: str) -> str:
    tree = work(arm)
    if arm in HISTORIES:
        if (
            tree.is_symlink()
            or not (tree / ".git").is_file()
            or not (tree / "scripts/live/quartet_worker.py").is_file()
            or phase2_checkout_root(tree) != phase2_checkout_root(ROOT)
            or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
            != HISTORIES[arm]
            or subprocess.check_output(["git", "branch", "--show-current"], cwd=tree).strip()
        ):
            raise ValueError("历史工作树未准备或版本不符")
        expected = (tree / ".cache/p343-bridge.sha256").read_text(encoding="utf-8")
        if digest(tree) != expected:
            raise ValueError("历史适配后内容发生变化")
        return expected
    return digest(tree)


def register(history: bool) -> Row:
    revs = {"off": git_sha(), "on": git_sha(), **(HISTORIES if history else {})}
    versions = {}
    for arm in revs:
        cfg = config(arm)
        cfg.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
        versions[arm] = cfg.versions()
    if set(versions["on"]) != {"intake"} or any(v for k, v in versions.items() if k != "on"):
        raise ValueError("策略污染对照")
    if len({c.seed_id for c in tasks() if c.seed_id}) != len(tasks()):
        raise ValueError("需要独立开发旅程")
    return dict(
        protocol=PROTOCOL,
        batch=QUARTET_BATCH,
        population="validation",
        candidate="intake",
        scoring_version=SCORING_VERSION,
        card_receipt_version=CARD_RECEIPT_VERSION,
        history=history,
        revisions=revs,
        trees={a: prepared_digest(a) for a in revs},
        checkout=str(phase2_checkout_root(ROOT)),
        paths={a: str(work(a)) for a in revs},
        versions=versions,
        schedule=[[a, c.case_id, n] for a, c, n in schedule(history)],
        model="deepseek-flash",
        profile="human",
        output_max=32768,
        start_cny=str(QUARTET_START),
        cap_cny=str(QUARTET_CAP),
    )


def check_receipts(row: Row) -> None:
    if row["arm"] == "a":
        if (
            row["memory_requests"]
            or row["requests"] != row["party_observation"]["observed_requests"]
        ):
            raise ValueError("A 不应有后台提取")
    else:
        require_memory(row)


def perform(history: bool, budget: Budget) -> None:
    base = _database_url()
    if base.host != "127.0.0.1" or base.port != 57438:
        raise ValueError("仅限本机隔离库")
    if subprocess.check_output(
        ["git", "status", "--porcelain", "--", "backend", "eval", "scripts", "data"], cwd=ROOT
    ).strip():
        raise ValueError("请先冻结评测代码")
    manifest = register(history)
    budget.check_authorization()
    before, total = budget.totals()
    if total != QUARTET_START or budget.daily_limit() != 60:
        raise ValueError("预算起点或日限不符")
    DIRECTORY.mkdir(mode=0o700, exist_ok=False)
    for arm in manifest["revisions"]:
        (DIRECTORY / arm).mkdir(mode=0o700)
    (DIRECTORY / "manifest.json").write_text(
        json.dumps(dict(manifest, ledger=[before, str(total)])), encoding="utf-8"
    )
    (DIRECTORY / "trials.jsonl").touch(mode=0o600, exist_ok=False)
    for pos, (arm, case, n) in enumerate(schedule(history)):
        tree = work(arm)
        if (
            budget.totals() != (before, total)
            or total >= QUARTET_CAP
            or digest(tree) != manifest["trees"][arm]
        ):
            raise ValueError("版本或共享账本变化")
        subprocess.run(
            [sys.executable, "-m", "scripts.live.quartet_worker", "--live", str(pos)],
            cwd=tree,
            env={
                **os.environ,
                "PYTHONPATH": str(tree),
                "PYTHONUNBUFFERED": "1",
                "DATABASE_URL": base.render_as_string(hide_password=False),
            },
            check=True,
        )
        rows = load_rows(DIRECTORY)
        r = rows[-1]
        if len(rows) != pos + 1 or (r["arm"], r["case_id"], r["repeat"]) != (arm, case.case_id, n):
            raise ValueError("试次与登记不符")
        check_receipts(r)
        before += r["requests"]
        total += Decimal(r["cost_cny"])
        if budget.totals() != (before, total) or total != Decimal(r["ledger_after"]):
            raise ValueError("核账异常")


def delivery(group: list[Row]) -> Row:
    return dict(
        turns=sum(len(r["turns"]) for r in group),
        declared=sum(r["party_observation"]["declared"] for r in group),
        declarations_preserved=sum(
            r["party_observation"]["declared"]
            and r["party_observation"]["final_no_children"] is True
            for r in group
        ),
        forms=sum(r["form_submissions"] for r in group),
        selected=sum(bool(r["selected_hotels"]) for r in group),
        drafts=sum(r["draft_exists"] for r in group),
        prior_score_successes=sum(r["prior_card_score"]["success"] for r in group),
        changed_scores=sum(r["prior_card_score"]["success"] != r["success"] for r in group),
        **{
            k: sum(r["party_observation"][k] for r in group)
            for k in ("max_tokens_stops", "missing_stop_reason", "observed_requests")
        },
        **{
            k: sum(r[k] for r in group)
            for k in (
                "memory_requests",
                "memory_responses",
                "memory_unavailable",
                "memory_max_tokens_stops",
                "memory_missing_stop_reason",
            )
        },
    )


def opportunities(log: Path, rows: list[Row], version: str) -> Row:
    """原更新之前可安全补齐的机会。与写入回执分开，既不查题面也不查胜负。"""
    inspected = eligible = 0
    by_session = set()
    fields: dict[str, int] = {}
    index = 0
    with log.open(encoding="utf-8") as src:
        for line in src:
            if line.startswith("TRIAL "):
                index += 1
            if not line.startswith("TRACE "):
                continue
            item = json.loads(line[6:])
            if item["ev"] != "intake_inspected":
                continue
            if index >= len(rows) or rows[index]["arm"] != "on" or item["policy"] != version[:16]:
                raise ValueError("机会日志与策略不符")
            inspected += 1
            if item["missing"]:
                eligible += 1
                by_session.add(index)
                for name in item["missing"]:
                    if (
                        name not in {"rooms", "child_ages", "start_date", "end_date"}
                        or item["blocked"]
                    ):
                        raise ValueError("非法补写字段")
                    fields[name] = fields.get(name, 0) + 1
    if index != len(rows):
        raise ValueError("机会日志不完整")
    return dict(
        inspected_updates=inspected,
        repairable_updates=eligible,
        repairable_sessions=len(by_session),
        fields=fields,
    )


def analyze(budget: Budget) -> Row:
    m = json.loads((DIRECTORY / "manifest.json").read_bytes())
    ledger = m.pop("ledger")
    history = m["history"]
    if m != register(history) or Decimal(ledger[1]) != QUARTET_START:
        raise ValueError("仅可在冻结提交复核")
    rows = load_rows(DIRECTORY)
    review_ordered(schedule(history), rows, ledger, SCORING_VERSION)
    for r in rows:
        check_receipts(r)
    entries = budget.entries()
    count = sum(r["requests"] for r in rows)
    ids = [e.request_id for e in entries if e.kind == "attempt"][ledger[0] : ledger[0] + count]
    if len(set(ids)) != count or set(ids) - {e.request_id for e in entries if e.kind == "settled"}:
        raise ValueError("存在未结算请求")
    cost = verify_costs(rows, ledger, budget)
    if Decimal(cost) > QUARTET_CAP - QUARTET_START:
        raise ValueError("试次超出登记预算")
    receipts = read_traces(DIRECTORY, rows, m["revisions"])
    log = DIRECTORY.with_name("p343-live.log")
    versions = m["versions"]["on"]
    groups = {a: [r for r in rows if r["arm"] == a] for a in m["revisions"]}
    summary = {a: delivery(g) for a, g in groups.items()}
    cd = [r for r in rows if r["arm"] in ("off", "on")]
    checks = dict(
        **m,
        trials_sha256=file_hash(DIRECTORY / "trials.jsonl"),
        incremental=compare_groups(cd, "off"),
        stages=events(log, rows, versions),
        verified_actions=verified_actions(log, rows, versions),
        eligible_opportunities=opportunities(log, rows, versions["intake"]),
    )
    if len(checks["verified_actions"]) > checks["eligible_opportunities"]["repairable_updates"]:
        raise ValueError("执行无预检")
    result = screen(cd, tasks(), checks, retrospective=False)
    cases = {c.case_id: c for c in tasks()}
    historical = {a: _profile(g, cases) for a, g in groups.items() if a in HISTORIES}
    # 保留每次原判和变更方向，不导出对话、标识符或本机路径。
    outcomes = [
        dict(
            arm=r["arm"],
            case_id=r["case_id"],
            repeat=r["repeat"],
            success=r["success"],
            prior=r["prior_card_score"]["success"],
            clicked=r["prior_card_score"]["clicked"],
            first_pass=r["first_pass"],
            reason=r["reason"],
        )
        for r in rows
    ]
    return dict(
        registration={k: v for k, v in m.items() if k not in {"paths", "checkout"}},
        ledger_cny=cost,
        ledger_requests=count,
        receipts=receipts,
        delivery=summary,
        historical_descriptive_only=historical,
        outcomes=outcomes,
        stages=checks["stages"],
        assessment=result,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--report", action="store_true")
    parser.add_argument("--pair-only", action="store_true")
    args = parser.parse_args()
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
    history = not args.pair_only
    if args.prepare and history:
        for a in HISTORIES:
            prepare_history(work(a), a)
            stamp = work(a) / ".cache/p343-bridge.sha256"
            stamp.parent.mkdir(mode=0o700, exist_ok=True)
            stamp.write_text(digest(work(a)), encoding="utf-8")
    if not args.live:
        print(json.dumps(register(history), indent=2))
        return
    refuse_live_under_pytest(True)
    configure_profile("human")
    for k in CAP_NAMES.values():
        os.environ[k] = "0"
    if os.environ.setdefault("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(QUARTET_CAP)) != str(QUARTET_CAP):
        raise ValueError("外部额度不符")
    os.environ["TRAVEL_HISTORY_BATCH"] = QUARTET_BATCH
    settings = load_runtime_settings(os.environ)
    budget = runtime_budget(ROOT, settings, phase2=True)
    with exclusive(root / "trip14/serial.lock"):
        perform(history, budget)


if __name__ == "__main__":
    main()
