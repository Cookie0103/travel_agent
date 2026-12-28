"""P-365 的只读评测配置。执行时不搜索，复现算法见 policy_search.rebuild。"""

import hashlib
import json

from backend.tools.skill_config import SkillConfig
from eval.v3.cases import ROOT

ARCHIVE = ROOT / "docs/phase2/evidence/monthly/return12.json"
RECIPE = ARCHIVE.with_name("return12-policy.json")


def frozen_results() -> bytes:
    data = ARCHIVE.read_bytes()
    if (
        hashlib.sha256(data).hexdigest()
        != "ce17d1d87351fd22fe99eb637188c26623691b68881e67bb86eabff40b948d01"
    ):
        raise ValueError("开发回归归档变化")
    return data


def checked(skills: SkillConfig) -> SkillConfig:
    # 只验证评测配置的组合，不连接数据库。执行时仍会校验实际 DSN。
    skills.authorize(evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32)
    return skills


def policy() -> SkillConfig:
    """读取重建配置，逐项核对原登记的六个指纹。"""
    skills = SkillConfig.model_validate_json(RECIPE.read_bytes())
    if skills.versions() != json.loads(frozen_results())["versions"]:
        raise ValueError("配置不符合 P-365 冻结版本")
    return checked(skills)
