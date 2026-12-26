"""在两个干净的、分离 HEAD 的临时工作树重建历史评测环境，不发起网络请求。"""

import hashlib
import io
import subprocess
import tarfile
from pathlib import Path

from eval.v3.cases import ROOT
from eval.v3.historical import AFTER, BEFORE, BRIDGE
from scripts.live.historical_incident import PATCHED

P335 = "f559b451e2d40fe9da2c904a6cc36fb87fb4a672"

PINNED = {
    BEFORE: "1665703fa80505d161bbd54b8a5e603f743a77ac9543e8ef374c75f1132055b5",
    AFTER: "b97f648fa38a8309e521874ba86e4f132c34358ab4bff94db9e0785c0da1d970",
}


def digest(root: Path) -> str:
    h = hashlib.sha256()
    for directory in ("backend", "eval", "scripts", "data"):
        for p in sorted((root / directory).rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc":
                h.update(
                    p.relative_to(root).as_posix().encode()
                    + b"\0"
                    + hashlib.sha256(p.read_bytes()).digest()
                )
    return h.hexdigest()


def check_tree(work: Path, version: str) -> None:
    if work.is_symlink() or not (work / ".git").is_file():
        raise ValueError("仅接受专用的 linked worktree")

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=work, text=True).strip()

    if (
        git("rev-parse", "HEAD") != version
        or git("branch", "--show-current")
        or git("status", "--porcelain", "--ignored")
        or Path(git("rev-parse", "--show-toplevel")).resolve() != work.resolve()
    ):
        raise ValueError("需要对应的全新独立工作树")


def prepare(base: Path) -> dict[str, str]:
    old = base / "p335-early"
    new = base / "p335-current"
    check_tree(old, BEFORE)
    check_tree(new, AFTER)

    bridge(old)
    for version, work in ((BEFORE, old), (AFTER, new)):
        for key in (
            "eval/v3/historical.py",
            "backend/providers/claude_agent/budget.py",
            "scripts/live/historical_trial.py",
        ):
            (work / key).write_bytes(source_at(P335, key))
        if digest(work) != PINNED[version]:
            raise ValueError("重建内容与冻结树不同，禁止付费")
    return PINNED.copy()


def source_at(ref: str, path: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{ref}:{path}"], cwd=ROOT)


def bridge(old: Path) -> None:
    def overlay(ref: str, paths: str) -> None:
        blob = subprocess.check_output(["git", "archive", ref, "--", *paths.split()], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(blob)) as source:
            source.extractall(old, filter="data")

    def adapt(path: str, before: str, after: str) -> None:
        p = old / path
        content = p.read_text(encoding="utf-8")
        if content.count(before) != 1:
            raise ValueError("历史适配入口改变")
        p.write_text(content.replace(before, after), encoding="utf-8")

    overlay(
        BRIDGE,
        """
    backend/adapters/evaluation_faults.py backend/adapters/evaluation_world.py
    backend/adapters/google_maps.py backend/adapters/live_data.py
    backend/adapters/tracing.py backend/domain/catalog.py backend/adapters/open_meteo.py
    backend/adapters/rakuten.py backend/domain/external_data.py backend/domain/geo.py
    backend/domain/plans.py backend/domain/place_names.py
    backend/domain/place_name_variants.txt backend/domain/place_name_variants.LICENSE
    backend/services/plans.py backend/services/runs.py backend/tools/travel.py
    backend/profile.py backend/providers/claude_agent/guard.py
    backend/providers/claude_agent/live.py backend/providers/claude_agent/worker.py
    eval/commerce/trials.py eval/commerce/parameters.py""",
    )
    overlay(
        AFTER,
        """
    backend/limits.py backend/providers/claude_agent/budget.py
    backend/providers/claude_agent/ledger.py backend/providers/claude_agent/paid_eval.py
    backend/providers/claude_agent/request.py backend/providers/claude_agent/http.py
    backend/providers/claude_agent/response.py backend/adapters/evaluation_places.py
    backend/domain/draft_feedback.py backend/services/draft_feedback.py
    backend/persistence/temporary.py data/eval_world data/osaka.py
    data/supplements/osaka-tourism-v1 eval/core eval/v3 eval/cases/business305
    eval/grading""",
    )
    (old / "eval/v3/scoring_levels.py").write_bytes(
        subprocess.check_output(
            ["git", "show", AFTER + ":backend/domain/validation_levels.py"], cwd=ROOT
        )
    )
    adapt(
        "eval/v3/tiers.py",
        "from backend.domain.validation_levels import",
        "from eval.v3.scoring_levels import",
    )
    p = old / "eval/v3/run.py"
    s = p.read_text(encoding="utf-8")
    s = s.replace(
        "from backend.domain.commerce_market import ScoringMarket", "ScoringMarket = object"
    )
    s = s.replace("from backend.services.hotel_commerce import DisplayScoring", "")
    s = s.replace(
        "from backend.tools.skill_config import SkillConfig, SkillPlacement",
        "from backend.tools.skill_config import SkillConfig",
    )
    s = s.replace(
        "from eval.commerce.trials import Market, market, market_from_world, scoring_market",
        "from eval.commerce.trials import Market, market_from_world",
    )
    s = s.replace("from eval.v3.feedback_replay import archive_frames", "")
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
    s = s.replace("            selection_market=selection_market,", "", 1)
    s = s.replace("            private_workspace=private_workspace,", "", 1)
    s = s.replace("        private_workspace=private_workspace,", "")
    s = s.replace("config.skills.feedback_hints() is not None", "False").replace(
        "if config.skills.record_reflection:", "if False:"
    )
    p.write_text(s, encoding="utf-8")

    overlay(BEFORE, "backend/services/planning.py")
    adapt(
        "backend/services/planning.py",
        "cached_rain(db, request, now, live.evaluation_today)",
        "cached_rain(db, request, now, live.evaluation_today, "
        "evaluation_calendar=live.evaluation_weather_calendar)",
    )


def prepare_legacy(
    old: Path, *, monthly: bool = False, followup: bool = False, reliability: bool = False
) -> None:
    """P-336 仅移植历史模型计费、回执、数据和评分环境。移除桥接版本的候选 Skill 加载器。"""
    from eval.v3.triangle import LEGACY

    if sum((monthly, followup, reliability)) > 1:
        raise ValueError("只能选择一个登记批次")
    check_tree(old, LEGACY)
    bridge(old)
    runner = old / "eval/v3/run.py"
    runner.write_text(
        runner.read_text(encoding="utf-8")
        .replace("import EXPERIMENTAL_SKILLS, SkillName", "import SkillName")
        .replace("(*get_args(SkillName), *EXPERIMENTAL_SKILLS)", "get_args(SkillName)"),
        encoding="utf-8",
    )
    path = "backend/tools/travel.py"
    newer = (old / path).read_text(encoding="utf-8")
    before = source_at(LEGACY, path).decode()
    start = newer.index(
        '                    if live.data_mode == "synthetic" and live.evaluation_today'
    )
    end = newer.index("                    result = replace(", start)
    anchor = (
        "                    info = next((o for o in observed if o.recovered_from), observed[-1])\n"
    )
    if before.count(anchor) != 1:
        raise ValueError("历史回执位置改变")
    before = before.replace(
        "ExternalDataError, external_code\n", "ExternalDataError, external_code, supplier_refusal\n"
    )
    (old / path).write_text(before.replace(anchor, anchor + newer[start:end]), encoding="utf-8")
    worker = old / "backend/providers/claude_agent/worker.py"
    s = worker.read_text(encoding="utf-8").replace(
        "repair_definitions, skill_definitions", "repair_definitions"
    )
    s = s.replace(
        "skill_definitions(repair_definitions(definitions, rounds), skills)",
        "repair_definitions(definitions, rounds)",
    )
    s = (
        s[: s.index("            for name in skills.candidate_names():")]
        + s[s.index("            snapshot_prompt(payload, context, system, snapshot)") :]
    )
    worker.write_text(s, encoding="utf-8")
    settings = "backend/providers/claude_agent/settings.py"
    (old / settings).write_bytes(source_at(BEFORE, settings))
    fix_scoring(old)
    adapter = "c6fb38d" if followup else "8d65dd1" if monthly else "7cd8cc2"
    files = [
        "eval/v3/historical.py",
        "eval/v3/triangle.py",
        "backend/providers/claude_agent/budget.py",
        "scripts/live/historical_trial.py",
    ]
    if monthly or followup or reliability:
        files.append("eval/v3/monthly.py")
    for key in files:
        data = (ROOT / key).read_bytes() if reliability else source_at(adapter, key)
        (old / key).write_bytes(data)
    if reliability:
        align_shutdown(old)
    if (old / "eval/evolve").exists() or "candidate_names" in s:
        raise ValueError("历史树混入演化模块")


def align_shutdown(old: Path) -> None:
    """只对独立的历史实验树应用相同的退出等待，不引入新工具或更改鉴权。"""
    if old.name != "p339-legacy" or old.is_symlink() or not (old / ".git").is_file():
        raise ValueError("须为独立的 P-339 历史快照")
    target = old / "backend/providers/claude_agent/guard.py"
    text = target.read_text(encoding="utf-8")
    anchor = "target=server.serve_forever, daemon=True"
    if text.count(anchor) != 1:
        raise ValueError("历史守卫退出位置与预期不同")
    target.write_text(
        text.replace(
            anchor, 'target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True'
        ),
        encoding="utf-8",
    )


def adapt_legacy_scoring(old: Path) -> None:
    # 老 schema 没有兴趣引用字段，保持默认空元组。只适配旧端评测读取。
    if digest(old) != PINNED[BEFORE] or old.is_symlink():
        raise ValueError("需使用冻结的旧端快照")
    fix_scoring(old)
    if digest(old) != PATCHED:
        raise ValueError("旧端评测适配失败")


def fix_scoring(old: Path) -> None:
    target = old / "eval/v3/edit_goals.py"
    content = target.read_text(encoding="utf-8")
    if content.count("i.interest_citations,") != 1:
        raise ValueError("适配目标错误")
    target.write_text(
        content.replace("i.interest_citations,", 'getattr(i, "interest_citations", ()),'),
        encoding="utf-8",
    )


if __name__ == "__main__":
    prepare(ROOT / ".cache")
    adapt_legacy_scoring(ROOT / ".cache/p335-early")
    print({BEFORE: PATCHED, AFTER: PINNED[AFTER]})
