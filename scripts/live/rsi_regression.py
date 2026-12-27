"""P-365 原 12 条旅程的单批已知题回归。默认只打印登记，不运行模型。"""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from backend.providers.claude_agent.budget import (
    REGRESSION_BATCH as BATCH,
)
from backend.providers.claude_agent.budget import (
    REGRESSION_CAP as CAP,
)
from backend.providers.claude_agent.budget import (
    REGRESSION_RETIRED,
    Budget,
    regression_pilot,
)
from backend.providers.claude_agent.budget import (
    REGRESSION_START as START,
)
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root
from backend.providers.claude_agent.paid_eval import PaidStage
from backend.tools.skill_config import SkillConfig
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT, V3Case
from eval.v3.outcome_score import VERSION
from eval.v3.regression import DIRECTORY, fingerprint
from eval.v3.run import TrialConfig, _database_url, git_sha
from eval.v3.score import SCORING_VERSION
from scripts.devtools.rsi_history import retired_cases
from scripts.devtools.rsi_outcomes import _source
from scripts.live.quartet_worker import run_one_trial
from scripts.live.rsi_sample import configured_budget, write_once
from scripts.live.triangle import followup_policy

type Row = dict[str, Any]


def schedule() -> list[tuple[V3Case, int]]:
    rows = _source()["trials"]
    keys = [(r["case_id"], r["repeat"]) for r in rows if r["arm"] == "on"]
    cases = retired_cases({cid for cid, _ in keys})
    if (
        len(keys) != 36
        or len(cases) != 12
        or set(keys) != {(cid, i) for cid in cases for i in (1, 2, 3)}
        or not all(c.seed_id for c in cases.values())
        or len({c.seed_id for c in cases.values()}) != 12
    ):
        raise ValueError("历史脚本或分母错误")
    return [(cases[cid], i) for cid, i in keys]


def policy() -> SkillConfig:
    skills = followup_policy().model_copy(update={"repair_intent": True})
    skills.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return skills


def tree_hash() -> str:
    tree = hashlib.sha256()
    for folder in (
        "backend",
        "eval/v3",
        "eval/evolve",
        "eval/core",
        "eval/grading",
        "scripts/live",
        "data/eval_world",
    ):
        for p in sorted((ROOT / folder).rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                tree.update(
                    p.relative_to(ROOT).as_posix().encode() + b"\0" + bytes.fromhex(file_hash(p))
                )
    return tree.hexdigest()


def registration(tasks: list[tuple[V3Case, int]], skills: SkillConfig) -> Row:
    return dict(
        batch=BATCH,
        model="deepseek-flash",
        profile="human",
        max_output=32768,
        schedule=[fingerprint(c, n) for c, n in tasks],
        start=str(START),
        cap=str(CAP),
        head=git_sha(),
        tree=tree_hash(),
        versions=skills.versions(),
        scoring=SCORING_VERSION,
        delivery=VERSION,
        minimum=dict(success=22, hits=10, stable=8),
    )


def check_start(budget: Budget) -> None:
    base = _database_url()
    if base.host != "127.0.0.1" or base.port != 57438 or base.query:
        raise ValueError("只允许本机隔离评测库")
    if (
        not regression_pilot()
        or not budget.phase2
        or budget.local
        or budget.currency != "CNY"
        or budget.totals() != (42834, START)
        or not 0 < budget.daily <= 60
        or DIRECTORY.exists()
    ):
        raise ValueError("已登记或起始账本、日限、批次不符")
    budget.check_minimum_requests(36)


def perform(budget: Budget) -> None:
    check_start(budget)
    tasks, skills = schedule(), policy()
    manifest = registration(tasks, skills)
    stage = PaidStage(BATCH, 36, DIRECTORY / "paid.jsonl")
    if stop := stage.trial_start(datetime.now(UTC)):
        raise ValueError(stop)
    DIRECTORY.mkdir(mode=0o700, exist_ok=False)
    write_once(DIRECTORY / "registration.json", manifest)
    meta = dict(
        git_sha=manifest["tree"],
        run_name=BATCH,
        trial_group=BATCH,
        profile="human",
        model_route="deepseek",
    )
    before, total = budget.totals()
    for i, (case, n) in enumerate(tasks):
        if (
            tree_hash() != manifest["tree"]
            or git_sha() != manifest["head"]
            or budget.totals() != (before, total)
            or total >= CAP
            or stage.trial_start(datetime.now(UTC))
        ):
            raise ValueError("触发停止条件，禁止追加或重采")
        budget.check_authorization()
        config = TrialConfig(True, False, DIRECTORY, meta, budget, skills=skills, paid_stage=stage)
        print("START", i + 1, case.case_id, n, flush=True)
        rows, stop = run_one_trial(case, n, config)
        after, balance = budget.totals()
        if len(rows) != 1:
            raise ValueError("试次缺失，禁止重跑")
        row = rows[0]
        row.update(requests=after - before, ledger_after=str(balance))
        write_once(DIRECTORY / f"{i:02d}.result", row)
        print(
            "END",
            i + 1,
            case.case_id,
            n,
            after - before,
            str(balance - START),
            row["delivery_v1"]["delivered"],
            row.get("infra_error"),
            stop,
            flush=True,
        )
        if (
            stop
            or after <= before
            or balance > CAP
            or balance - total != Decimal(row["cost_cny"])
            or row["case_id"] != case.case_id
            or row["repeat"] != n
            or row["delivery_v1"]["version"] != VERSION
            or len(stage.completed) != i + 1
        ):
            raise ValueError("额度、执行或记账异常，保留结果，不重跑")
        before, total = after, balance


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if not args.live:
        print(json.dumps(registration(schedule(), policy()), indent=2))
        return
    if REGRESSION_RETIRED:
        raise SystemExit("一次性开发回归已结束，禁止重跑")
    with exclusive(phase2_checkout_root(ROOT) / ".cache/trip14/serial.lock"):
        perform(configured_budget(BATCH, CAP))


if __name__ == "__main__":
    main()
