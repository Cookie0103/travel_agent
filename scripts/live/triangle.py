"""P-336 历史、同版关闭、同版开候选。一次登记，不重采，不覆盖已付费试次。"""

import argparse
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from backend.adapters.external_api import CAP_NAMES
from backend.domain.commitments import APPROVED
from backend.providers.claude_agent.budget import (
    FOLLOWUP_BATCH,
    MONTHLY_BATCH,
    RELIABILITY_BATCH,
    TRIANGLE_BATCH,
)
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from eval.core.guard import refuse_live_under_pytest, refuse_retired_rsi
from eval.evolve.commitments import select_program
from eval.evolve.party import learn
from eval.v3 import monthly
from eval.v3.business_report import load_rows, review_ordered
from eval.v3.business_suite import LOCK_SHA
from eval.v3.cases import ROOT, V3Case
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
MONTHLY_OUTPUT = ROOT / ".cache/p337-paired"
MONTHLY_PATHS = {"legacy": "p337-legacy", "off": "p337-current", "on": "p337-current"}
MONTHLY_TREE = "48c154ba5ba94386a53dd1589a6721c249572afc597347ba7f82ea03a28ff098"
MONTHLY_START = "234.83777000"


@dataclass(frozen=True)
class Batch:
    protocol: str
    output: Path
    paths: dict[str, str]
    tree: str
    start: str
    stop: str = STOP
    cap: str = "263"

    def cases(self) -> list[V3Case]:
        if self.protocol == RELIABILITY_BATCH:
            return monthly.sample(42)[24:]
        if self.protocol == FOLLOWUP_BATCH:
            return monthly.sample(24)[12:]
        if self.protocol == MONTHLY_BATCH:
            return monthly.sample(12)
        return draw()


BASE = Batch(TRIANGLE_BATCH, OUTPUT, PATHS, LEGACY_TREE, START)
PILOT = Batch(MONTHLY_BATCH, MONTHLY_OUTPUT, MONTHLY_PATHS, MONTHLY_TREE, MONTHLY_START)
FOLLOWUP = Batch(
    FOLLOWUP_BATCH,
    ROOT / ".cache/p338-paired",
    {"legacy": "p338-legacy", "off": "p338-current", "on": "p338-current"},
    "be4683b5f78fdee73ce4c5e28d317b705b070f372afb8cb5e967110cbdb881b7",
    "246.89032040",
    "268",
    "273",
)


RELIABILITY = Batch(
    RELIABILITY_BATCH,
    ROOT / ".cache/p339-paired",
    {"legacy": "p339-legacy", "off": "p339-current", "on": "p339-current"},
    "7ff07ec940bcf84ecc2b6ab7a85de5a69bf9e1670edafb44ddab34ee1197bdb9",
    "261.63723812",
    "289",
    "292",
)


def add_batch(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--monthly", dest="batch", action="store_const", const=PILOT, default=BASE)
    group.add_argument("--reliability", dest="batch", action="store_const", const=RELIABILITY)
    group.add_argument("--followup", dest="batch", action="store_const", const=FOLLOWUP)


def reliability_policy() -> SkillConfig:
    from eval.evolve.party_clause import learn as clauses

    policy = followup_policy()
    assert policy.dispatch is not None
    updated = policy.model_copy(
        update={"dispatch": policy.dispatch.model_copy(update={"party": clauses()})}
    )
    updated.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return updated


def followup_policy() -> SkillConfig:
    from backend.tools.dispatch import Dispatch
    from eval.evolve.hotel_followup import learn as display
    from eval.evolve.visit_clause import learn as clause

    skills = monthly_policy().model_copy(
        update={"dispatch": Dispatch(clause=clause(), display=display())}
    )
    skills.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return skills


def monthly_policy() -> SkillConfig:
    from eval.evolve.lookup_program import experiment
    from eval.evolve.visit_search import learn as learn_visits

    lookup = experiment()
    if not lookup.approved_for_review:
        raise ValueError("空搜候选被反例淘汰")
    skills = SkillConfig(
        edit_recovery=candidate(),
        party_actions=learn(),
        visit_program=learn_visits(),
        lookup_program=lookup.candidate,
    )
    skills.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return skills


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
    if root.name in (
        PATHS["on"],
        MONTHLY_PATHS["on"],
        FOLLOWUP.paths["on"],
        RELIABILITY.paths["on"],
    ) and git("status", "--porcelain"):
        raise ValueError("现版候选树必须干净")
    return git("rev-parse", "HEAD")


def freeze(*, batch: Batch = BASE) -> dict[str, Any]:
    pilot = batch != BASE
    paths, legacy_tree = batch.paths, batch.tree
    old = OUTPUT.parent / paths["legacy"]
    new = OUTPUT.parent / paths["on"]
    if detached(old) != LEGACY or digest(old) != legacy_tree:
        raise ValueError("历史树与审核版不同")
    revision = detached(new)
    tree = digest(new)
    select = {
        RELIABILITY_BATCH: reliability_policy,
        FOLLOWUP_BATCH: followup_policy,
        MONTHLY_BATCH: monthly_policy,
        TRIANGLE_BATCH: treatment,
    }
    skills = select[batch.protocol]()
    if not pilot and (skills.party_actions != learn() or skills.visit_steps != select_program()):
        raise ValueError("离线搜索无法重建已审核组合")
    skills.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return dict(
        protocol=batch.protocol,
        seed=monthly.SEED if pilot else SEED,
        **({"split": monthly.SPLIT_SHA} if pilot else {}),
        suite=LOCK_SHA,
        schedule=[list(x) for x in schedule(batch.cases())],
        revisions=dict(legacy=LEGACY, off=revision, on=revision),
        paths=paths,
        trees=dict(legacy=legacy_tree, off=tree, on=tree),
        checkout=str(phase2_checkout_root(ROOT)),
        model="deepseek-flash",
        profile="human",
        interaction_version=INTERACTION_VERSION,
        scoring_version=SCORING_VERSION,
        versions=dict(legacy={}, off={}, on=skills.versions()),
        stop=batch.stop,
        repeat=3,
    )


def review(
    rows: list[dict[str, Any]], ledger: list[Any], *, partial: bool = False, batch: Batch = BASE
) -> None:
    cases = batch.cases()
    index = {c.case_id: c for c in cases}
    review_ordered(
        [(a, index[k], n) for a, k, n in schedule(cases)],
        rows,
        ledger,
        SCORING_VERSION,
        partial=partial,
    )


def execute(resume: bool, *, batch: Batch = BASE) -> None:
    directory, origin = batch.output, batch.start
    load_dotenv(ROOT / ".env", override=False)
    configure_profile("human")
    for k in CAP_NAMES.values():
        os.environ[k] = "0"
    if os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY", batch.cap) != batch.cap:
        raise ValueError("不能覆盖外部额度")
    os.environ.update(
        TRAVEL_HISTORY_BATCH=batch.protocol,
        TRAVEL_PHASE2_LEDGER_CAP_CNY=batch.cap,
    )
    budget = runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)
    budget.check_authorization()
    count, amount = budget.totals()
    expected = freeze(batch=batch)
    registration = directory / "manifest.json"
    rows: list[dict[str, Any]] = []
    if not budget.daily_limit() or digest(ROOT) != expected["trees"]["on"]:
        raise ValueError("日限或调度器版本不一致")
    if resume:
        manifest = json.loads(registration.read_bytes())
        start = manifest.pop("ledger")
        if manifest != expected or start[1] != origin:
            raise ValueError("登记版本变化")
        rows = load_rows(directory)
        review(rows, start, partial=True, batch=batch)
        verify_costs(rows, start, budget)
        if (
            count != start[0] + sum(r["requests"] for r in rows)
            or str(amount) != (rows[-1]["ledger_after"] if rows else start[1])
            or len(rows) >= 2
            and all(r.get("infra_error") for r in rows[-2:])
        ):
            raise ValueError("账本、试次或连续设施错误，不能自动续跑")
    else:
        if str(amount) != origin:
            raise ValueError("累计起点已变")
        directory.mkdir(mode=0o700)
        for arm in ARMS:
            (directory / arm).mkdir(mode=0o700)
        (directory / "trials.jsonl").touch(mode=0o600)
        registration.write_text(
            json.dumps(dict(expected, ledger=[count, str(amount)]), indent=2), encoding="utf-8"
        )
    run_registered(directory, expected, rows, amount)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--live", action="store_true")
    group.add_argument("--resume", action="store_true")
    add_batch(parser)
    args = parser.parse_args()
    refuse_retired_rsi(args.live or args.resume)
    refuse_live_under_pytest(True)
    with exclusive(phase2_checkout_root(ROOT) / ".cache/trip14/serial.lock"):
        execute(args.resume, batch=args.batch)


if __name__ == "__main__":
    main()
