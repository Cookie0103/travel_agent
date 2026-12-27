"""只读核验 P-365 登记。一次性付费执行入口已移除。"""

import argparse
import hashlib
import json

from backend.providers.claude_agent.budget import REGRESSION_BATCH as BATCH
from backend.providers.claude_agent.budget import REGRESSION_CAP as CAP
from backend.providers.claude_agent.budget import REGRESSION_START as START
from backend.tools.skill_config import SkillConfig
from eval.evolve.policy import policy as policy
from eval.v3.cases import V3Case
from eval.v3.outcome_score import VERSION
from eval.v3.regression import fingerprint
from eval.v3.score import SCORING_VERSION
from scripts.devtools.rsi_pairs import Row
from scripts.devtools.rsi_regression_review import MINIMUM, REGISTRATION, archive
from scripts.devtools.rsi_regression_review import schedule as schedule


def registration(tasks: list[tuple[V3Case, int]], skills: SkillConfig) -> Row:
    saved = archive()
    manifest = dict(
        batch=BATCH,
        model="deepseek-flash",
        profile="human",
        max_output=32768,
        schedule=[fingerprint(c, n) for c, n in tasks],
        start=str(START),
        cap=str(CAP),
        head=saved["head"],
        tree=saved["tree"],
        versions=skills.versions(),
        scoring=SCORING_VERSION,
        delivery=VERSION,
        minimum=MINIMUM.copy(),
    )
    encoded = json.dumps(manifest, ensure_ascii=False, default=str).encode()
    if hashlib.sha256(encoded).hexdigest() != REGISTRATION:
        raise ValueError("策略或脚本与冻结登记不符")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help=argparse.SUPPRESS)
    if parser.parse_args().live:
        raise SystemExit("一次性开发回归已结束，禁止重跑")
    print(json.dumps(registration(schedule(), policy()), indent=2))


if __name__ == "__main__":
    main()
