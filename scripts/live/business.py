"""真实模型、固定供应、独立用户的三次配对。只在明确选择 --live 或 --resume 时联网。"""

import argparse
import json
import os
import re
import subprocess
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

from backend.adapters.external_api import CAP_NAMES
from backend.limits import ProbeError, read_budget
from backend.persistence.temporary import temporary_database
from backend.providers.claude_agent.budget import PHASE2_REVIEW_AT, Budget
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from eval.core.database import database_evaluation, selector_runner
from eval.core.guard import refuse_live_under_pytest
from eval.v3.business_report import ARMS, POLICIES, load_rows, report, reviewed_rows, schedule
from eval.v3.business_suite import LOCK, audit, file_hash, inputs, locked
from eval.v3.cases import ROOT, V3Case
from eval.v3.edit_observation import INTERACTION_VERSION
from eval.v3.feasibility import check_cases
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


def execute(
    cases: list[V3Case],
    directory: Path,
    budget: Budget,
    limit: Decimal,
    *,
    pilot: bool,
    resume: bool,
) -> None:
    base = _database_url()
    if base.host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("只接受本机专用库")
    # 执行与续跑的业务代码、合成世界、判分器须能由同一个提交还原。
    dirty = subprocess.run(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "backend",
            "eval",
            "scripts",
            "data",
            "pyproject.toml",
            "uv.lock",
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=10,
    )
    if dirty.returncode or dirty.stdout:
        raise ValueError("评测代码存在未提交变更")
    if not resume:
        directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    configs = {}
    head = git_sha()
    for arm in ARMS:
        target = directory / arm
        target.mkdir(exist_ok=resume)
        skills = SkillConfig(directory=POLICIES / arm)
        meta = dict(
            git_sha=head,
            run_name=f"{directory.name}-{arm}",
            trial_group=directory.name,
            profile="human",
            model_route="deepseek",
        )
        configs[arm] = TrialConfig(True, False, target, meta, budget, skills=skills)
    versions = {arm: c.skills.versions() for arm, c in configs.items()}
    expected = dict(
        git_sha=head,
        scoring_version=SCORING_VERSION,
        interaction_version=INTERACTION_VERSION,
        model="deepseek-flash",
        profile="human",
        live=True,
        repeat=3,
        files={p.name: file_hash(p) for p in inputs(pilot)},
        cases=[c.case_id for c in cases],
        versions=versions,
    )
    path = directory / "manifest.json"
    out = directory / "trials.jsonl"
    count, amount = budget.totals()
    if resume:
        manifest = json.loads(path.read_bytes())
        start = manifest.pop("ledger")
        if manifest != expected:
            raise ValueError("模型、代码、题目或判分变动，拒绝拼接")
        completed = load_rows(directory)
        reviewed_rows(cases, completed, start, SCORING_VERSION, partial=True)
        if (
            start[0] + sum(r["requests"] for r in completed) != count
            or Decimal(completed[-1]["ledger_after"] if completed else start[1]) != amount
        ):
            raise ValueError("共享账本存在未归属费用，拒绝补抽")
    else:
        completed = []
        path.write_text(json.dumps(dict(expected, ledger=[count, str(amount)])), encoding="utf-8")
        out.touch(mode=0o600)
    if any(c.memory.l3.present or c.memory.l3.absent for c in cases):
        os.environ[PROMPT_ENV] = "1"
    with temporary_database(base, "eval") as url, selector_runner() as runner:
        require_snapshot_database(cases, True, url.render_as_string(hide_password=False))

        async def run() -> None:
            async with database_evaluation(url) as business:
                streak = 0
                before, total = count, amount
                for arm, case, trial in list(schedule(cases))[len(completed) :]:
                    config = configs[arm]
                    if config.skills.versions() != versions[arm]:
                        raise ValueError("候选版本变化")
                    if total >= limit or budget.totals() != (before, total):
                        raise ValueError("余额不足或另有付费运行")
                    rows: list[dict[str, object]] = []
                    stop = await run_all(
                        business,
                        [case],
                        trial,
                        config,
                        max_cny=None,
                        on_row=rows.append,
                        skip={(case.case_id, t) for t in range(1, trial)},
                    )
                    if stop or len(rows) != 1:
                        raise ValueError(stop or "未完成试验")
                    row = rows[0]
                    after, balance = budget.totals()
                    row.update(arm=arm, requests=after - before, ledger_after=str(balance))
                    with out.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(row, default=str, ensure_ascii=False) + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    print(
                        arm,
                        case.case_id,
                        trial,
                        row["status"],
                        row["requests"],
                        row["cost_cny"],
                        flush=True,
                    )
                    streak = streak + 1 if row.get("infra_error") else 0
                    if streak >= 2 or after <= before:
                        raise ValueError("基础设施异常或无付费请求")
                    before, total = after, balance

        runner.run(run())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    suite = parser.add_mutually_exclusive_group()
    suite.add_argument("--pilot", action="store_true")
    suite.add_argument("--sample", action="store_true")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--audit", action="store_true")
    for name in ("live", "resume", "report"):
        modes.add_argument(f"--{name}", metavar="RUN")
    args = parser.parse_args(argv)
    refuse_live_under_pytest(bool(args.live or args.resume))
    try:
        cases = locked(args.pilot, sample=args.sample)
        if args.audit:
            if not args.pilot and audit() != json.loads(LOCK.read_bytes()):
                raise ValueError("来源审计与冻结清单不符")
            with selector_runner() as runner:
                findings = runner.run(check_cases(cases))
            failures = [(f.case_id, f.check_id) for f in findings if not f.possible]
            print(json.dumps(dict(tasks=len(cases), supply_checks=len(findings), failed=failures)))
            return int(bool(failures))
        name = args.live or args.resume or args.report
        if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name):
            raise ValueError("运行名只能用字母数字、下划线和短横线")
        directory = ROOT / ".cache" / name
        if directory.is_symlink():
            raise ValueError("运行目录不得为软链接")
        if not args.report:
            load_dotenv(ROOT / ".env", override=False)
            os.environ["LLM_PROVIDER"] = "deepseek"
            for key in CAP_NAMES.values():
                os.environ[key] = "0"
            configure_profile("human")
            key = "TRAVEL_PHASE2_LEDGER_CAP_CNY"
            cap = min(PHASE2_REVIEW_AT, read_budget(os.environ.get(key, str(PHASE2_REVIEW_AT))))
            os.environ[key] = str(cap)
            budget = runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)
            budget.check_authorization()
            with exclusive(phase2_checkout_root(ROOT) / ".cache/trip14/serial.lock"):
                execute(
                    cases,
                    directory,
                    budget,
                    cap - Decimal("3.50"),
                    pilot=args.pilot,
                    resume=bool(args.resume),
                )
        print(
            json.dumps(
                report(directory, args.pilot, sample=args.sample), ensure_ascii=False, indent=2
            )
        )
    except (OSError, ProbeError, ValueError, KeyError, TypeError, ArithmeticError) as error:
        print(f"评测未通过，检查清单、回执、运行目录与阶段预算（{type(error).__name__}）。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
