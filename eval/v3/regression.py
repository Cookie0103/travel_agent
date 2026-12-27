"""已知 12 个来源的一次性回归。逐场匹配登记的策略、脚本指纹和进度。"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from backend.providers.claude_agent.budget import REGRESSION_BATCH, REGRESSION_CAP, regression_pilot
from eval.v3.cases import ROOT, V3Case

if TYPE_CHECKING:
    from eval.v3.run import TrialConfig

DIRECTORY = ROOT / ".cache/p365-regression"


def fingerprint(case: V3Case, repeat: int) -> list[str | int]:
    digest = hashlib.sha256(case.model_dump_json().encode()).hexdigest()
    return [case.case_id, repeat, case.seed_id or "", digest]


def check_trial(case: V3Case, repeat: int, cfg: TrialConfig) -> None:
    stage = cfg.paid_stage
    if (
        not regression_pilot()
        or cfg.directory != DIRECTORY
        or not cfg.live
        or cfg.cloud
        or cfg.private_workspace
        or cfg.private_hotels
        or cfg.local_model
        or cfg.judge
        or cfg.judge_call
        or cfg.judge_check
        or cfg.structured
        or not cfg.skills.repair_intent
        or not cfg.skills.dispatch
        or not stage
        or stage.stage != REGRESSION_BATCH
        or stage.trials != 36
        or stage.path != (DIRECTORY / "paid.jsonl").resolve()
        or not cfg.budget
        or not cfg.budget.phase2
        or cfg.budget.local
        or cfg.budget.currency != "CNY"
        or cfg.budget.totals()[1] >= REGRESSION_CAP
        or cfg.meta.get("trial_group") != REGRESSION_BATCH
        or cfg.meta.get("run_name") != REGRESSION_BATCH
    ):
        raise ValueError("本次额度只允许原 12 条的登记回归")
    registered = json.loads((DIRECTORY / "registration.json").read_bytes())
    position = len(stage.completed)
    schedule = registered["schedule"]
    if (
        len(schedule) != 36
        or position >= 36
        or fingerprint(case, repeat) != schedule[position]
        or cfg.skills.versions() != registered["versions"]
        or cfg.meta.get("git_sha") != registered["tree"]
        or stage.completed != {f"{REGRESSION_BATCH}:{c}:{i}" for c, i, *_ in schedule[:position]}
    ):
        raise ValueError("脚本、版本、顺序或进度变化")
    # 入场即消耗该试次，进程崩溃也不可重新抽取。
    (DIRECTORY / f"{position:02d}.started").touch(exist_ok=False)
