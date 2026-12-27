"""历史对照的单任务入口。由主进程串行调度，校验上次落盘位置与共享账本。"""

import argparse
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.adapters.external_api import CAP_NAMES
from backend.persistence.temporary import temporary_database
from backend.providers.claude_agent.budget import (
    FOLLOWUP_BATCH,
    HISTORY_BATCH,
    MONTHLY_BATCH,
    RELIABILITY_BATCH,
    TRIANGLE_BATCH,
)
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from eval.core.database import database_evaluation, selector_runner
from eval.core.guard import refuse_live_under_pytest, refuse_retired_rsi
from eval.v3 import triangle
from eval.v3.cases import ROOT
from eval.v3.historical import ARMS, REVISIONS, draw, schedule
from eval.v3.run import (
    PROMPT_ENV,
    TrialConfig,
    _database_url,
    configure_profile,
    git_sha,
    require_snapshot_database,
    run_all,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("position", type=int)
    args = parser.parse_args()
    refuse_retired_rsi(args.live)
    refuse_live_under_pytest(args.live)
    configure_profile("human")
    os.environ[PROMPT_ENV] = "1"
    batch = os.environ.get("TRAVEL_HISTORY_BATCH")
    three = batch in (TRIANGLE_BATCH, MONTHLY_BATCH, FOLLOWUP_BATCH, RELIABILITY_BATCH)
    if batch not in (
        TRIANGLE_BATCH,
        HISTORY_BATCH,
        MONTHLY_BATCH,
        FOLLOWUP_BATCH,
        RELIABILITY_BATCH,
    ):
        raise ValueError("未登记对照批次")
    root = ROOT.parent / ("p336-paired" if three else "p335-paired")
    if batch == MONTHLY_BATCH:
        root = ROOT.parent / "p337-paired"
    if batch == FOLLOWUP_BATCH:
        root = ROOT.parent / "p338-paired"
    if batch == RELIABILITY_BATCH:
        root = ROOT.parent / "p339-paired"
    if not root.is_dir():
        raise ValueError("未登记试次")
    # 父调度器意外退出后不能让续跑进程与尚未结算的旧 worker 重复消费同一位置。
    with exclusive(root / "worker.lock"):
        run_position(root, args.position, batch, three)


def run_position(root: Path, position: int, batch: str, three: bool) -> None:
    manifest = json.loads((root / "manifest.json").read_bytes())
    if batch in (MONTHLY_BATCH, FOLLOWUP_BATCH, RELIABILITY_BATCH):
        from eval.v3.monthly import SPLIT_SHA, sample

        if manifest.get("split") != SPLIT_SHA:
            raise ValueError("月测分层不同")
        cases = (
            sample(42)[24:]
            if batch == RELIABILITY_BATCH
            else sample(24)[12:]
            if batch == FOLLOWUP_BATCH
            else sample(12)
        )
    else:
        cases = triangle.draw() if three else draw()
    sequence = triangle.schedule(cases) if three else schedule(cases)
    revisions = manifest["revisions"] if three else REVISIONS
    rows = (root / "trials.jsonl").read_bytes().splitlines()
    if (
        position != len(rows)
        or position >= len(sequence)
        or manifest["schedule"] != [list(x) for x in sequence]
        or manifest["protocol"] != batch
        or three
        and revisions["legacy"] != triangle.LEGACY
        or three
        and revisions["off"] != revisions["on"]
        or any(os.environ.get(k) != "0" for k in CAP_NAMES.values())
    ):
        raise ValueError("未获调度的试次或非零供应商额度")
    arm, cid, n = sequence[position]
    if git_sha() != revisions[arm] or ROOT.name != manifest["paths"][arm]:
        raise ValueError("历史版本错误")
    settings = load_runtime_settings(os.environ)
    base = _database_url()
    if (
        base.host != "127.0.0.1"
        or base.port != 57438
        or (settings.provider, settings.model) != ("deepseek", "deepseek-flash")
        or phase2_checkout_root(ROOT) != Path(manifest["checkout"])
    ):
        raise ValueError("模型、数据库或共用账本错误")
    budget = runtime_budget(ROOT, settings, phase2=True)
    budget.check_authorization()
    before, total = budget.totals()
    if (
        manifest["ledger"][0] + sum(json.loads(line)["requests"] for line in rows) != before
        or Decimal(json.loads(rows[-1])["ledger_after"] if rows else manifest["ledger"][1]) != total
        or total >= Decimal(manifest["stop"])
        or not budget.daily_limit()
    ):
        raise ValueError("其他运行发生了费用或已到停止线")
    skills = SkillConfig()
    if batch == RELIABILITY_BATCH and arm == "on":
        from scripts.live.triangle import reliability_policy

        skills = reliability_policy()
    elif batch == FOLLOWUP_BATCH and arm == "on":
        from scripts.live.triangle import followup_policy

        skills = followup_policy()
    elif batch == MONTHLY_BATCH and arm == "on":
        from scripts.live.triangle import monthly_policy

        skills = monthly_policy()
    elif three and arm == "on":
        from scripts.live.triangle import treatment

        skills = treatment()
    elif not three and arm == ARMS[1]:
        from scripts.live.edit_program import candidate

        skills = SkillConfig(edit_recovery=candidate())
    if skills.versions() != manifest["versions"][arm]:
        raise ValueError("恢复策略变化")
    case = next(c for c in cases if c.case_id == cid)
    dest = root / arm
    meta = dict(
        git_sha=revisions[arm],
        run_name=f"{batch}-{arm}",
        trial_group=batch,
        profile="human",
        model_route="deepseek",
    )
    config = TrialConfig(True, False, dest, meta, budget, skills=skills)
    with temporary_database(base, "eval") as url, selector_runner() as runner:
        require_snapshot_database([case], True, url.render_as_string(hide_password=False))

        async def run() -> None:
            async with database_evaluation(url) as business:
                received: list[dict[str, Any]] = []
                stop = await run_all(
                    business,
                    [case],
                    n,
                    config,
                    max_cny=None,
                    on_row=received.append,
                    skip={(cid, t) for t in range(1, n)},
                )
                if len(received) != 1:
                    raise ValueError(stop or "没有试次")
                row = received[0]
                after, balance = budget.totals()
                if after == before:
                    raise ValueError(f"没有模型请求，{row.get('infra_error')}")
                row.update(arm=arm, requests=after - before, ledger_after=str(balance))
                with (root / "trials.jsonl").open("a", encoding="utf-8") as handle:
                    print(json.dumps(row, default=str, ensure_ascii=False), file=handle, flush=True)
                    os.fsync(handle.fileno())
                print(
                    "TRIAL",
                    position + 1,
                    arm,
                    cid,
                    n,
                    row["status"],
                    row["requests"],
                    row["cost_cny"],
                    row["total_s"],
                    row.get("infra_error"),
                    flush=True,
                )
                if stop or balance - total != Decimal(row["cost_cny"]):
                    raise ValueError(stop or "费用不符")

        runner.run(run())


if __name__ == "__main__":
    main()
