"""A/B 历史业务与隔离的四臂评测环境。只在全新历史工作树打补丁，不能启动模型。"""

import shutil
import subprocess
from pathlib import Path

from eval.v3.cases import ROOT
from scripts.live.historical_snapshot import check_tree

HISTORIES = {
    "a": "55082a115cc6f17b0427f00e7b47ebf035245ceb",
    "b": "dedcf84afe3619b5d64189e53ad50d95cbd8428c",
}
_P = "backend/providers/claude_agent/"
# 不覆盖原旅行提示、技能、工具选择、模型编排、记忆规则、业务校验器与排序。
_FILES = """
backend/profile.py backend/limits.py backend/persistence/temporary.py
backend/domain/commerce_parameters.py backend/domain/commerce_market.py
backend/domain/draft_feedback.py backend/domain/external_data.py
backend/domain/geo.py backend/domain/place_names.py backend/domain/place_name_variants.txt
backend/domain/place_name_variants.LICENSE backend/domain/validation_levels.py
backend/domain/execution.py backend/domain/tool_facts.py
backend/adapters/tracing.py backend/adapters/hotel_trace.py
backend/adapters/evaluation_faults.py backend/adapters/evaluation_world.py
backend/adapters/evaluation_places.py backend/adapters/live_data.py backend/adapters/open_meteo.py
eval/core eval/grading eval/v3 eval/simulator eval/commerce/parameters.py
eval/cases/p2v2/p2v2-validation.jsonl eval/cases/p2v2/split-manifest.json
scripts/__init__.py scripts/live/__init__.py scripts/live/quartet_worker.py
data/eval_world data/osaka.py data/supplements/osaka-tourism-v1
"""
_PROVIDER = """
admission application budget environment events feedback_receipts guard http ledger live
paid_eval request response settings structured
"""


def prepare_history(old: Path, arm: str) -> None:
    if arm not in HISTORIES or old != ROOT / ".cache" / ("p343-" + arm):
        raise ValueError("只接受四组对照历史工作树")
    check_tree(old, HISTORIES[arm])
    _adapt(old, arm)


def _adapt(old: Path, arm: str) -> None:
    # 只复制共同计量、供给与评分；保留历史工具参数、检索排序和提示拼装。
    def read(key: str) -> str:
        return (old / key).read_text(encoding="utf-8")

    def write(key: str, text: str) -> None:
        p = old / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def adapt(key: str, before: str, after: str) -> None:
        s = read(key)
        if s.count(before) != 1:
            raise ValueError(f"{key}: 历史接口不一致 {before[:60]}")
        write(key, s.replace(before, after))

    def section(key: str, first: str, last: str) -> str:
        s = (ROOT / key).read_text(encoding="utf-8")
        return s[s.index(first) : s.index(last, s.index(first))]

    for key in [*_FILES.split(), *(_P + n + ".py" for n in _PROVIDER.split())]:
        files = [key]
        if (ROOT / key).is_dir():
            files = (
                subprocess.check_output(["git", "ls-files", "-z", "--", key], cwd=ROOT)
                .decode("utf-8")
                .rstrip("\0")
                .split("\0")
            )
        for path in files:
            (old / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, old / path)
    key = "backend/domain/catalog.py"
    write(
        key,
        read(key)[: read(key).index("class Source(")]
        + section(key, "class Source(", "class Article(")
        + read(key)[read(key).index("class Article(") :]
        + "\n"
        + section(key, "INDOOR_CATEGORIES =", "def place_category("),
    )
    # 只保留 explicit_none 观测函数，避免把同行自动恢复移到历史组。
    key = "backend/tools/party_recovery.py"
    write(key, "import re, unicodedata\n" + section(key, "_REF =", "def omitted_party("))
    key = "backend/domain/travel_request.py"
    adapt(key, "def same_city(", section(key, "def city_key(", "def same_city(") + "def same_city(")
    key = "backend/domain/evidence.py"
    adapt(
        key,
        "def evidence_conditions(",
        section(key, "HOTEL_OFFER_FIELDS =", "def evidence_conditions(")
        + "def evidence_conditions(",
    )
    key = "backend/domain/plans.py"
    write(
        key,
        read(key)
        + "\nfrom pydantic import JsonValue\nfrom backend.domain.travel_request import pace_of\n"
        + section(key, "EVALUATION_DRAFT_SCOPE =", "class PlanDraft("),
    )
    # 只移植评估所需的 verified_places，不启用反馈流程。
    key = "backend/services/draft_feedback.py"
    write(key, section(key, '"""', "async def observe_feedback("))
    key = "backend/services/runs.py"
    adapt(
        key,
        "from datetime import datetime",
        "from datetime import datetime, date\n"
        "from backend.domain.travel_request import tokyo_today",
    )
    adapt(
        key,
        "        trace_cloud: bool = False,",
        "        trace_cloud: bool = False,\n"
        "        travel_today: Callable[[],date] = tokyo_today,",
    )
    adapt(
        key,
        "        self.trace_cloud = trace_cloud",
        "        self.travel_today = travel_today\n        self.trace_cloud = trace_cloud",
    )
    write(
        key,
        read(key).replace(
            "TravelService(self.database)", "TravelService(self.database, today=self.travel_today)"
        ),
    )
    # 旧 worker 只接入合成供给、统一时钟和调用上限；原始 system/prefix 拼装不变。
    adapt(
        "backend/tools/travel.py",
        "await forecast(live.http, live.usage, point, request)",
        "await forecast(live.http, live.usage, point, request, data_mode=live.data_mode, "
        "today=live.evaluation_today,evaluation_calendar=live.evaluation_weather_calendar)",
    )
    world_imports = (
        "\nfrom backend.adapters.evaluation_world import EvaluationWorld"
        "\nfrom backend.profile import planning_limits"
    )
    key = _P + "database_tools.py"
    adapt(
        key,
        "from backend.adapters.live_data import LiveData",
        "from backend.adapters.live_data import LiveData" + world_imports,
    )
    write(
        key,
        read(key)
        .replace(
            "evaluation_fault: EvaluationFault | None = None,",
            "evaluation_fault: EvaluationFault | None = None,"
            " evaluation_world: EvaluationWorld | None = None,",
        )
        .replace("current().max_calls", "planning_limits(automated=True).max_calls")
        .replace("current().max_validations", "planning_limits(automated=True).max_validations"),
    )
    adapt(
        key,
        "database.engine.url.render_as_string(hide_password=False),",
        "database.engine.url.render_as_string(hide_password=False),evaluation_world,",
    )
    adapt(
        key,
        "evaluation_fault=evaluation_fault",
        "evaluation_fault=evaluation_fault, evaluation_world=evaluation_world",
    )
    adapt(
        key,
        "        self.executor = TravelToolExecutor(",
        """        if evaluation_world is not None:
            self.travel.today=lambda:evaluation_world.today
        self.executor = TravelToolExecutor(""",
    )
    key = _P + "worker.py"
    adapt(
        key,
        "from backend.limits import Provider",
        "from backend.limits import Provider" + world_imports,
    )
    adapt(
        key,
        "        if evaluation_fault:\n            validate_fault(",
        """        world = TypeAdapter(EvaluationWorld | None).validate_python(
            payload.get("evaluation_world")
        )
        if evaluation_fault or world is not None:
            validate_fault(""",
    )
    adapt(
        key,
        'database_dsn=dsn if isinstance(dsn, str) else ""',
        'database_dsn=dsn if isinstance(dsn, str) else "", world=world',
    )
    adapt(
        key,
        "            evaluation_fault=evaluation_fault,",
        "            evaluation_fault=evaluation_fault, evaluation_world=world,",
    )
    adapt(
        key, "max_turns=current().max_turns", "max_turns=planning_limits(automated=True).max_turns"
    )
    # 历史模型也需要看到相同的模拟日历，保留各版的 snapshot / guidance 布局。
    adapt(
        key,
        "            system = travel_prompt(repair_rounds(rounds)) + ",
        "            "
        + section(key, "    evaluation_today = world.today", '    if variant == "no_tools":')
        .strip()
        .replace("\n", "\n        ")
        + "\n            system = travel_prompt(repair_rounds(rounds)) + calendar + ",
    )
    key = "backend/tools/skill_config.py"
    write(
        key,
        """from pydantic import BaseModel, ConfigDict
from backend.adapters.evaluation_faults import is_eval_database
class SkillConfig(BaseModel):
    model_config = ConfigDict(extra="forbid",frozen=True)
    def versions(self): return {}
    def authorize(self,*,evaluation,dsn):
        if not evaluation or not is_eval_database(dsn): raise ValueError("历史快照仅供评测")
    def feedback_hints(self): return None
    @property
    def variant(self): return "full"
    @property
    def record_reflection(self): return False
""",
    )
    key = _P + "live.py"
    adapt(key, "import live_definitions, skill_definitions", "import live_definitions")
    block = section(
        key,
        "    if skill_config is not None and (\n        skill_config.placement",
        "    budget = runtime_budget",
    )
    adapt(key, block, "")
    # 去掉仅现代组支持的商业排序附加报表；score_trial 和逐条检查不变。
    key = "eval/v3/run.py"
    s = read(key)
    for line in (
        "from backend.services.hotel_commerce import DisplayScoring",
        "from eval.commerce.trials import Market, market, market_from_world, scoring_market",
        "from eval.commerce.trials import evaluate as evaluate_commerce",
        "from eval.v3.feedback_replay import archive_frames",
    ):
        s = s.replace(line, "")
    s = s.replace(
        "from backend.tools.skill_config import SkillConfig, SkillPlacement",
        "from backend.tools.skill_config import SkillConfig\nMarket = dict",
    )
    s = s.replace(
        "            executor.configure_skills(skills, evaluation=True)",
        "            assert not skills.versions()",
    )
    s = (
        s[: s.index("        selection_market = scoring_market(")]
        + s[s.index("    fixture = (", s.index("        selection_market = scoring_market(")) :]
    )
    s = (
        s[: s.index('    if world is not None:\n        gate = row["rule_gate"]')]
        + s[s.index('    if case.seed_id:\n        row["seed_id"]') :]
    )
    s = s.replace("            display_scoring=display_scoring,", "").replace(
        "            limit_tool_calls=True,", ""
    )
    if arm == "a":
        # A 只能主动调用 propose_memory；禁止为它补装后台抽取器。
        s = s.replace("from backend.services.memory_extractor import MemoryExtractor", "")
        s = (
            s[: s.index("            memory_extractor=(")]
            + s[
                s.index(
                    "        )\n    else:\n        service = RunService(",
                    s.index("            memory_extractor=("),
                ) :
            ]
        )
        adapt(
            "eval/v3/user.py",
            "extraction = await self.service.memory_settled(view.run_id)",
            "extraction = None",
        )
    write(key, s)
    adapt("eval/v3/edit_goals.py", "i.interest_citations,", 'getattr(i, "interest_citations", ()),')
    if arm == "a":
        adapt(
            "eval/grading/diagnostics.py",
            "from backend.services.memory_extractor import TOOL_NAME as MEMORY_EXTRACTOR",
            'MEMORY_EXTRACTOR = "memory_extractor"',
        )
    adapt("eval/simulator/run.py", "from eval.v1v2.run import manifest", "")
