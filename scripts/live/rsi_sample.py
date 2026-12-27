"""P-359 唯一一次公开开发采集。默认只列出登记信息，旧付费入口继续关闭。"""

import argparse
import hashlib
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from backend.adapters.external_api import CAP_NAMES
from backend.providers.claude_agent.budget import (
    SAMPLE_BATCH,
    SAMPLE_CAP,
    SAMPLE_RETIRED,
    SAMPLE_START,
    Budget,
    development_sample,
)
from backend.providers.claude_agent.environment import find_cli
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root, runtime_budget
from backend.providers.claude_agent.paid_eval import PaidStage
from backend.providers.claude_agent.settings import load_runtime_settings
from backend.tools.skill_config import SkillConfig
from eval.core.guard import refuse_live_under_pytest
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from eval.v3.decision_sample import DIRECTORY, IDS, cases
from eval.v3.run import PROMPT_ENV, TrialConfig, _database_url, configure_profile, git_sha
from eval.v3.score import SCORING_VERSION
from scripts.dev import configure_environment, pinned_cli
from scripts.live.quartet_worker import run_one_trial

type Row = dict[str, Any]


def registration() -> Row:
    # 排除题库目录、临时结果和独立研发中的候选。固定运行器、工具与合成供给。
    paths = sorted(
        p
        for d in ("backend", "eval/v3", "eval/core", "scripts/live", "data/eval_world")
        for p in (ROOT / d).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )
    tree = hashlib.sha256()
    for p in paths:
        tree.update(p.relative_to(ROOT).as_posix().encode() + b"\0" + bytes.fromhex(file_hash(p)))
    selected = [(part, c) for part in IDS for c in cases(part)]
    if len(selected) != 8 or len({c.seed_id for _, c in selected}) != 8:
        raise ValueError("开发来源重复或数量错误")
    return dict(
        batch=SAMPLE_BATCH,
        model="deepseek-flash",
        profile="human",
        max_output=32768,
        schedule=[[s, c.case_id, c.seed_id] for s, c in selected],
        start=str(SAMPLE_START),
        cap=str(SAMPLE_CAP),
        scoring=SCORING_VERSION,
        tree=tree.hexdigest(),
        head=git_sha(),
    )


def write_once(path: Path, data: Row) -> None:
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, default=str)
        file.flush()
        os.fsync(file.fileno())


def check_start(budget: Budget) -> None:
    base = _database_url()
    if base.host != "127.0.0.1" or base.port != 57438 or base.query:
        raise ValueError("只可使用项目本机隔离评测库")
    if (
        not development_sample()
        or not budget.phase2
        or budget.local
        or budget.currency != "CNY"
        or budget.totals() != (42680, SAMPLE_START)
        or not 0 < budget.daily <= 60
    ):
        raise ValueError("批次、日限或起始账本不匹配")
    budget.check_authorization()


def perform(budget: Budget) -> None:
    check_start(budget)
    manifest = registration()
    DIRECTORY.mkdir(mode=0o700, exist_ok=False)
    write_once(DIRECTORY / "registration.json", manifest)
    stage = PaidStage(SAMPLE_BATCH, 8, DIRECTORY / "paid.jsonl")
    before, total = budget.totals()
    for split in IDS:
        folder = DIRECTORY / split
        folder.mkdir(mode=0o700)
        for case in cases(split):
            if (
                registration() != manifest
                or budget.totals() != (before, total)
                or total >= SAMPLE_CAP
                or stage.trial_start(datetime.now(UTC))
            ):
                raise ValueError("触发停止条件，禁止追加或重复")
            budget.check_authorization()
            meta = dict(
                git_sha=manifest["tree"],
                run_name=SAMPLE_BATCH,
                trial_group=SAMPLE_BATCH,
                profile="human",
                model_route="deepseek",
            )
            config = TrialConfig(
                True,
                False,
                folder,
                meta,
                budget,
                skills=SkillConfig(record_decisions=True),
                paid_stage=stage,
            )
            print("START", case.case_id, flush=True)
            rows, stop = run_one_trial(case, 1, config)
            after, balance = budget.totals()
            if len(rows) != 1:
                raise ValueError("试次缺失，禁止重跑")
            row = rows[0]
            row.update(requests=after - before, ledger_after=str(balance))
            write_once(folder / f"{case.case_id}.result", row)
            print(
                "END",
                case.case_id,
                after - before,
                str(balance - total),
                str(balance - SAMPLE_START),
                "stop" if stop or row.get("infra_error") else "recorded",
                flush=True,
            )
            if (
                stop
                or row.get("infra_error")
                or row["memory_unavailable"]
                or row["memory_expected"] != row["memory_responses"]
                or row["memory_max_tokens_stops"]
                or row["memory_missing_stop_reason"]
                or row["party_observation"]["missing_stop_reason"]
                or row["party_observation"]["max_tokens_stops"]
                or after <= before
                or balance > SAMPLE_CAP
                or balance - total != Decimal(row["cost_cny"])
                or row["requests"]
                != row["memory_requests"] + row["party_observation"]["observed_requests"]
                or not (folder / f"{case.case_id}.inputs").is_file()
            ):
                raise ValueError("设施、用量或采集出现缺口，保留原回执，不重跑")
            before, total = after, balance


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if not args.live:
        print(json.dumps(registration(), indent=2))
        return
    if SAMPLE_RETIRED:
        raise SystemExit("P-359 开发采集已结束，只可使用 rsi_preflight --sample-review 复核")
    with exclusive(phase2_checkout_root(ROOT) / ".cache/trip14/serial.lock"):
        perform(configured_budget(SAMPLE_BATCH, SAMPLE_CAP))


def configured_budget(batch: str, cap: Decimal) -> Budget:
    refuse_live_under_pytest(True)
    configure_environment()
    pinned_cli()
    find_cli(os.environ)
    configure_profile("human")
    root = phase2_checkout_root(ROOT)
    values = dotenv_values(root / ".env")
    for key in ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "DAILY_BUDGET_CNY"):
        os.environ[key] = values.get(key) or ""
    os.environ["LLM_PROVIDER"] = "deepseek"
    os.environ[PROMPT_ENV] = "1"
    for key in CAP_NAMES.values():
        os.environ[key] = "0"
    for key, value in (
        ("TRAVEL_HISTORY_BATCH", batch),
        ("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(cap)),
    ):
        if os.environ.setdefault(key, value) != value:
            raise ValueError("已有批次或金额不一致")
    return runtime_budget(ROOT, load_runtime_settings(os.environ), phase2=True)


if __name__ == "__main__":
    main()
