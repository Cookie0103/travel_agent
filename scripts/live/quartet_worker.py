"""一个隔离开发试次。历史臂只依赖相同评测外壳，不能加载新候选。"""

import argparse
import json
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.adapters.external_api import CAP_NAMES
from backend.persistence.temporary import temporary_database
from backend.providers.claude_agent.budget import (
    LINK_BATCH,
    LINK_CAP,
    LINK_START,
    QUARTET_BATCH,
    QUARTET_CAP,
    QUARTET_START,
    link_pilot,
    quartet_pilot,
)
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from eval.core.database import database_evaluation, selector_runner
from eval.core.guard import refuse_live_under_pytest, refuse_retired_rsi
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

type Row = dict[str, Any]
IDS = ("va-mem-01-a", "va-mem-03-a")


@dataclass(frozen=True)
class Batch:
    name: str
    tag: str
    start: Decimal
    cap: Decimal
    ids: tuple[str, ...]


QUARTET = Batch(QUARTET_BATCH, "p343", QUARTET_START, QUARTET_CAP, IDS)
LINK = Batch(
    LINK_BATCH, "p344", LINK_START, LINK_CAP, ("va-mem-01-b", "va-mem-03-b", "va-amb-02-a")
)


def tasks(batch: Batch = QUARTET) -> list[V3Case]:
    cases = {c.case_id: c for c in frozen_cases("validation")}
    return [cases[k] for k in batch.ids]


def schedule(history: bool, batch: Batch = QUARTET) -> list[tuple[str, V3Case, int]]:
    if history and batch != QUARTET:
        raise ValueError("仅首次开发对照包含历史组")
    arms = ("off", "on", "a", "b") if history else ("off", "on")
    ordered = []
    for j, n in enumerate((1, 2, 3)):
        for i, case in enumerate(tasks(batch)):
            shift = (j + 2 * i) % len(arms) if batch == QUARTET else 0
            order = arms[shift:] + arms[:shift]
            for arm in order if (i + j) % 2 == 0 else order[::-1]:
                ordered.append((arm, case, n))
    return ordered


def config(arm: str, batch: Batch = QUARTET) -> SkillConfig:
    if arm != "on":
        return SkillConfig()
    if batch == LINK:
        from eval.evolve.revision_link import learned_pair

        enabled, actions = learned_pair()
        return SkillConfig(revision_link=enabled, party_actions=actions)
    from eval.evolve.intake import choose, search

    return SkillConfig(intake=choose(search()))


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


def run_position(folder: Path, index: int) -> None:
    manifest = json.loads((folder / "manifest.json").read_bytes())
    rows = [json.loads(line) for line in (folder / "trials.jsonl").read_bytes().splitlines()]
    batch = LINK if link_pilot() else QUARTET
    order = schedule(manifest["history"], batch)
    if (
        not (quartet_pilot() or link_pilot())
        or manifest["batch"] != batch.name
        or len(rows) != index
        or not 0 <= index < len(order)
        or manifest["schedule"] != [[a, c.case_id, r] for a, c, r in order]
        or any(os.environ.get(k) != "0" for k in CAP_NAMES.values())
    ):
        raise ValueError("开发批次或试次错误")
    arm, task, n = order[index]
    settings = load_runtime_settings(os.environ)
    base = _database_url()
    skills = config(arm, batch)
    if (
        ROOT != Path(manifest["paths"][arm])
        or git_sha() != manifest["revisions"][arm]
        or phase2_checkout_root(ROOT) != Path(manifest["checkout"])
        or base.host != "127.0.0.1"
        or base.port != 57438
        or (settings.provider, settings.model) != ("deepseek", "deepseek-flash")
        or skills.versions() != manifest["versions"][arm]
    ):
        raise ValueError("试次与冻结版本、模型或供给不一致")
    budget = runtime_budget(ROOT, settings, phase2=True)
    budget.check_authorization()
    start, amount = manifest["ledger"]
    before, total = budget.totals()
    if (
        Decimal(amount) != batch.start
        or budget.daily_limit() != 60
        or before != start + sum(r["requests"] for r in rows)
        or total != Decimal(rows[-1]["ledger_after"] if rows else amount)
    ):
        raise ValueError("账本不连续或额度变化")
    meta = dict(
        git_sha=git_sha(),
        run_name=f"{batch.name}-{arm}",
        trial_group=batch.name,
        profile="human",
        model_route="deepseek",
    )
    received, stop = run_one_trial(
        task, n, TrialConfig(True, False, folder / arm, meta, budget, skills=skills)
    )
    if len(received) != 1:
        raise ValueError("试次中断，不重复执行")
    row = received[0]
    after, balance = budget.totals()
    row.update(arm=arm, requests=after - before, ledger_after=str(balance))
    with (folder / "trials.jsonl").open("a", encoding="utf-8") as out:
        print(json.dumps(row, default=str, ensure_ascii=False), file=out, flush=True)
        os.fsync(out.fileno())
    print(
        "TRIAL",
        index + 1,
        arm,
        task.case_id,
        n,
        row["status"],
        row["requests"],
        row["cost_cny"],
        flush=True,
    )
    if (
        stop
        or row.get("infra_error")
        or before == after
        or balance - total != Decimal(row["cost_cny"])
    ):
        raise ValueError("调用异常或费用不符，保留记录并停止")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("index", type=int)
    args = parser.parse_args()
    refuse_retired_rsi(args.live)
    refuse_live_under_pytest(args.live)
    configure_profile("human")
    os.environ[PROMPT_ENV] = "1"
    base = ROOT.parent if ROOT.name in {"p343-a", "p343-b"} else ROOT / ".cache"
    folder = base / ("p344-paired" if link_pilot() else "p343-paired")
    if not folder.is_dir():
        raise ValueError("未登记")
    with exclusive(folder / "worker.lock"):
        run_position(folder, args.index)


if __name__ == "__main__":
    main()
