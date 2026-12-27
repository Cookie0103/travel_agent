"""P-335 前后版本串行交错。只在两个固定提交的本地隔离工作树中运行。"""

import argparse
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from backend.adapters.external_api import CAP_NAMES
from backend.providers.claude_agent.budget import HISTORY_BATCH
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from eval.core.guard import refuse_live_under_pytest, refuse_retired_rsi
from eval.v3.business_report import load_rows
from eval.v3.business_suite import LOCK_SHA
from eval.v3.cases import ROOT
from eval.v3.edit_observation import INTERACTION_VERSION
from eval.v3.historical import ARMS, REVISIONS, SEED, draw, schedule
from eval.v3.run import configure_profile
from eval.v3.score import SCORING_VERSION
from scripts.live.edit_program import candidate
from scripts.live.historical_incident import PATCHED, review_history, verify_costs
from scripts.live.historical_snapshot import PINNED, digest

DIRECTORIES = dict(zip(ARMS, ("p335-early", "p335-current"), strict=True))
OUTPUT = ROOT / ".cache/p335-paired"


def freeze() -> dict[str, Any]:
    cases = draw()
    return dict(
        protocol=HISTORY_BATCH,
        seed=SEED,
        suite=LOCK_SHA,
        schedule=[list(x) for x in schedule(cases)],
        revisions=REVISIONS,
        paths=DIRECTORIES,
        trees={k: digest(OUTPUT.parent / v) for k, v in DIRECTORIES.items()},
        checkout=str(phase2_checkout_root(ROOT)),
        model="deepseek-flash",
        profile="human",
        interaction_version=INTERACTION_VERSION,
        scoring_version=SCORING_VERSION,
        versions={ARMS[0]: {}, ARMS[1]: SkillConfig(edit_recovery=candidate()).versions()},
        stop="247.50",
        repeat=3,
    )


def verify_trees(manifest: dict[str, Any], *, patched: bool = False) -> None:

    expected = {arm: PINNED[rev] for arm, rev in REVISIONS.items()}
    if patched:
        expected[ARMS[0]] = PATCHED
    if manifest["trees"] != expected:
        raise ValueError("历史环境与冻结内容不同")


def compare_registration(
    manifest: dict[str, Any], expected: dict[str, Any], incident: bool
) -> None:
    verify_trees(expected, patched=True)
    verify_trees(manifest, patched=not incident)
    # 中断前的原始清单不改写。只允许已验证的旧端评分兼容补丁。
    if {**manifest, "trees": expected["trees"]} != expected:
        raise ValueError("已登记版本或抽样顺序有变化")


def execute(resume: bool) -> None:
    load_dotenv(ROOT / ".env", override=False)
    configure_profile("human")
    for k in CAP_NAMES.values():
        os.environ[k] = "0"
    if os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY", "255") != "255":
        raise ValueError("已有其他累计限额，未覆盖")
    os.environ["TRAVEL_HISTORY_BATCH"] = HISTORY_BATCH
    os.environ["TRAVEL_PHASE2_LEDGER_CAP_CNY"] = "255"
    budget = runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)
    budget.check_authorization()
    count, amount = budget.totals()
    expected = freeze()
    verify_trees(expected, patched=True)
    registration = OUTPUT / "manifest.json"
    if resume:
        manifest = json.loads(registration.read_bytes())
        start = manifest.pop("ledger")
        rows = load_rows(OUTPUT)
        incident = review_history(OUTPUT, rows, start, partial=True)
        compare_registration(manifest, expected, incident)

        verify_costs(rows, start, budget)
        if len(rows) >= 2 and all(x.get("infra_error") for x in rows[-2:]):
            raise ValueError("连续设施错误，请先核验故障原因")
        if (
            sum(r["requests"] for r in rows) + start[0] != count
            or Decimal(rows[-1]["ledger_after"] if rows else start[1]) != amount
            or [[r["arm"], r["case_id"], r["repeat"]] for r in rows]
            != expected["schedule"][: len(rows)]
        ):
            raise ValueError("有未归属费用或试次")
    else:
        OUTPUT.mkdir(mode=0o700)
        for arm in ARMS:
            (OUTPUT / arm).mkdir(mode=0o700)
        (OUTPUT / "trials.jsonl").touch(mode=0o600)
        registration.write_text(
            json.dumps(dict(expected, ledger=[count, str(amount)]), indent=2), encoding="utf-8"
        )
        rows = []
    run_registered(OUTPUT, expected, rows, amount)


def run_registered(
    directory: Path, expected: dict[str, Any], rows: list[dict[str, Any]], amount: Decimal
) -> None:
    for n, (arm, cid, i) in enumerate(expected["schedule"][len(rows) :], start=len(rows)):
        work = directory.parent / expected["paths"][arm]
        if amount >= Decimal(expected["stop"]) or digest(work) != expected["trees"][arm]:
            raise ValueError("到达开支暂停线或工作区内容改变")
        subprocess.run(
            [sys.executable, "-m", "scripts.live.historical_trial", "--live", str(n)],
            cwd=work,
            env={**os.environ, "PYTHONPATH": str(work), "PYTHONUNBUFFERED": "1"},
            check=True,
        )
        rows = load_rows(directory)
        r = rows[-1]
        if (
            len(rows) != n + 1
            or (r["arm"], r["case_id"], r["repeat"]) != (arm, cid, i)
            or r["requests"] <= 0
            or Decimal(r["ledger_after"]) != amount + Decimal(r["cost_cny"])
            or len(rows) >= 2
            and all(x.get("infra_error") for x in rows[-2:])
        ):
            raise ValueError("试次、账本不符或连续设施错误")
        amount = Decimal(r["ledger_after"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    refuse_retired_rsi(args.live or args.resume)
    refuse_live_under_pytest(True)
    with exclusive(phase2_checkout_root(ROOT) / ".cache/trip14/serial.lock"):
        execute(args.resume)


if __name__ == "__main__":
    main()
