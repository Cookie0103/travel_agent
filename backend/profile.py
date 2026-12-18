"""区分协议探针和完整规划。交互保留预算与超时，自动规划另设工具总量保护。"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Limits:
    max_calls: int | None
    max_turns: int | None
    max_attempts: int | None
    upstream_timeout: float
    worker_timeout: float
    process_timeout: float
    run_timeout: float
    run_caps: Mapping[str, int | None]  # 每个run的外部API次数
    daily_defaults: Mapping[str, int]  # 环境变量未设置时的每日上限
    first_byte_timeout: float = 0.0  # 秒；0=关闭。仅在尚无任何响应头时触发
    daily_cny_cap: bool = True  # False=不施加每日CNY上限(仅HUMAN)；账本预占/结算照常记录
    upstream_retries: int = 0  # 首字节停滞后的重试次数（每次独立预占并计入attempts）
    evidence_ttl_minutes: int = 15  # 酒店报价与路线估算证据的有效分钟数（地点/文章另计）
    max_validations: int | None = 4  # 首次校验+修复轮次总数；评测单因素变体另固定为1

    @property
    def request_worst_case(self) -> float:
        """一次受守卫请求的最长耗时：各次停滞重试 + 最后一次完整期限。"""
        return self.upstream_timeout + self.upstream_retries * self.first_byte_timeout


DEFAULT = Limits(
    16, 12, 12, 90, 210, 220, 240.0,
    {"geocode": 2, "places": 3, "routes": 30, "rakuten": 8, "weather": 2},
    {"geocode": 50, "places": 25, "routes": 150, "rakuten": 150, "weather": 200},
)  # fmt: skip
RELAXED = Limits(
    40, 30, 30, 120, 280, 290, 300.0,
    {"geocode": 5, "places": 15, "routes": 40, "rakuten": 20, "weather": 5},
    {"geocode": 100, "places": 150, "routes": 400, "rakuten": 300, "weather": 300},
)  # fmt: skip
HUMAN = Limits(
    None, None, 24, 120, 840, 850, 900.0,
    {"geocode": None, "places": None, "routes": None, "rakuten": None, "weather": None},
    {"geocode": 100, "places": 300, "routes": 600, "rakuten": 300, "weather": 300},
    first_byte_timeout=25.0, upstream_retries=2, daily_cny_cap=False,
    evidence_ttl_minutes=30, max_validations=4,
)  # fmt: skip
A7_LONG_PROFILE = "a7-long"
LOCAL_EVAL_PROFILE_ENV = "TRAVEL_LOCAL_EVAL_PROFILE"
A7_LONG = replace(
    RELAXED,
    first_byte_timeout=600,
    upstream_timeout=880,
    worker_timeout=900,
    process_timeout=910,
    run_timeout=920,
)
PROFILES = {"relaxed": RELAXED, "human": HUMAN}  # 人工手测用human；机器/评测保持default


def current(env: Mapping[str, str] = os.environ) -> Limits:
    name = env.get("TRAVEL_PROFILE", "")
    if name == A7_LONG_PROFILE and env.get(LOCAL_EVAL_PROFILE_ENV) == "1":
        return A7_LONG
    return PROFILES.get(name, DEFAULT)


def profile_name(env: Mapping[str, str] = os.environ) -> str:
    selected = current(env)
    if selected is A7_LONG:
        return A7_LONG_PROFILE
    return next((name for name, limits in PROFILES.items() if limits is selected), "default")


def planning_limits(*, automated: bool) -> Limits:
    """完整旅行任务共用的运行边界。独立协议探针及历史对照仍按原档位执行。"""
    profile = current()
    # 14 天可跨多轮检索和路线核验。给工具调用后的总结、协议重试留出请求空间。
    # 超时、每日配额、付费预占和失败去重仍单独生效。
    return replace(
        profile,
        max_calls=256 if automated else None,
        max_turns=None,
        max_attempts=272,
        max_validations=None,
        run_caps=dict.fromkeys(profile.run_caps),
    )
