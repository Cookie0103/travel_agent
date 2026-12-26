"""P-336 历史、同版关闭、同版开候选。一次登记，不重采，不覆盖已付费试次。"""

import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from backend.adapters.external_api import CAP_NAMES
from backend.domain.commitments import APPROVED
from backend.providers.claude_agent.budget import TRIANGLE_BATCH
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from eval.core.guard import refuse_live_under_pytest
from eval.evolve.commitments import select_program
from eval.evolve.party import learn
from eval.v3.business_report import load_rows, review_ordered
from eval.v3.business_suite import LOCK_SHA
from eval.v3.cases import ROOT
from eval.v3.edit_observation import INTERACTION_VERSION
from eval.v3.run import configure_profile
from eval.v3.score import SCORING_VERSION
from eval.v3.triangle import ARMS, LEGACY, SEED, draw, schedule
from scripts.live.edit_program import candidate
from scripts.live.historical_incident import verify_costs
from scripts.live.historical_pair import run_registered
from scripts.live.historical_snapshot import digest

OUTPUT = ROOT / ".cache/p336-paired"
PATHS = {"legacy": "p336-legacy", "off": "p336-current", "on": "p336-current"}
LEGACY_TREE = "63f7734480e0449ea05289cc4f8599022d46323419408a8d854aa318692eac3a"
START = "233.01329948"
STOP = "258"


def treatment() -> SkillConfig:
    return SkillConfig(
        edit_recovery=candidate(),
        party_actions=("no_children", "age_in_trip"),
        visit_steps=APPROVED,
    )


def detached(root: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    if root.is_symlink() or not (root / ".git").is_file() or git("branch", "--show-current"):
        raise ValueError("需要独立分离提交")
    if root.name == PATHS["on"] and git("status", "--porcelain"):
        raise ValueError("现版候选树必须干净")
    return git("rev-parse", "HEAD")


def freeze() -> dict[str, Any]:
    old = OUTPUT.parent / PATHS["legacy"]
    new = OUTPUT.parent / PATHS["on"]
    if detached(old) != LEGACY or digest(old) != LEGACY_TREE:
        raise ValueError("历史树与审核版不同")
    revision = detached(new)
    tree = digest(new)
    skills = treatment()
    if skills.party_actions != learn() or skills.visit_steps != select_program():
        raise ValueError("离线搜索无法重建已审核组合")
    skills.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return dict(
        protocol=TRIANGLE_BATCH,
        seed=SEED,
        suite=LOCK_SHA,
        schedule=[list(x) for x in schedule(draw())],
        revisions=dict(legacy=LEGACY, off=revision, on=revision),
        paths=PATHS,
        trees=dict(legacy=LEGACY_TREE, off=tree, on=tree),
        checkout=str(phase2_checkout_root(ROOT)),
        model="deepseek-flash",
        profile="human",
        interaction_version=INTERACTION_VERSION,
        scoring_version=SCORING_VERSION,
        versions=dict(legacy={}, off={}, on=skills.versions()),
        stop=STOP,
        repeat=3,
    )


def review(rows: list[dict[str, Any]], ledger: list[Any], *, partial: bool = False) -> None:
    cases = draw()
    index = {c.case_id: c for c in cases}
    review_ordered(
        [(a, index[k], n) for a, k, n in schedule(cases)],
        rows,
        ledger,
        SCORING_VERSION,
        partial=partial,
    )


def execute(resume: bool) -> None:
    load_dotenv(ROOT / ".env", override=False)
    configure_profile("human")
    for k in CAP_NAMES.values():
        os.environ[k] = "0"
    if os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY", "263") != "263":
        raise ValueError("不能覆盖外部额度")
    os.environ.update(TRAVEL_HISTORY_BATCH=TRIANGLE_BATCH, TRAVEL_PHASE2_LEDGER_CAP_CNY="263")
    budget = runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)
    budget.check_authorization()
    count, amount = budget.totals()
    expected = freeze()
    registration = OUTPUT / "manifest.json"
    rows: list[dict[str, Any]] = []
    if not budget.daily_limit() or digest(ROOT) != expected["trees"]["on"]:
        raise ValueError("日限或调度器版本不一致")
    if resume:
        manifest = json.loads(registration.read_bytes())
        start = manifest.pop("ledger")
        if manifest != expected or start[1] != START:
            raise ValueError("登记版本变化")
        rows = load_rows(OUTPUT)
        review(rows, start, partial=True)
        verify_costs(rows, start, budget)
        if (
            count != start[0] + sum(r["requests"] for r in rows)
            or str(amount) != (rows[-1]["ledger_after"] if rows else start[1])
            or len(rows) >= 2
            and all(r.get("infra_error") for r in rows[-2:])
        ):
            raise ValueError("账本、试次或连续设施错误，不能自动续跑")
    else:
        if str(amount) != START:
            raise ValueError("累计起点已变")
        OUTPUT.mkdir(mode=0o700)
        for arm in ARMS:
            (OUTPUT / arm).mkdir(mode=0o700)
        (OUTPUT / "trials.jsonl").touch(mode=0o600)
        registration.write_text(
            json.dumps(dict(expected, ledger=[count, str(amount)]), indent=2), encoding="utf-8"
        )
    run_registered(OUTPUT, expected, rows, amount)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--live", action="store_true")
    group.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    refuse_live_under_pytest(True)
    with exclusive(phase2_checkout_root(ROOT) / ".cache/trip14/serial.lock"):
        execute(args.resume)


if __name__ == "__main__":
    main()
