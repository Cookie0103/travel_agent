"""开发命令入口：为安装、检查、测试及本地数据库提供跨平台子进程调度。"""

from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def configure_environment() -> None:
    """统一子进程编码和缓存位置，不要求用户修改 shell 环境。"""
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    os.environ.setdefault("UV_CACHE_DIR", str(ROOT / ".cache" / "uv"))
    os.environ.setdefault("PRE_COMMIT_HOME", str(ROOT / ".cache" / "pre-commit"))


def run_command(
    command: Sequence[str], *, timeout: int | None = 300, cwd: Path | None = None
) -> int:
    """让失败退出码原样传播，并给缺少可执行文件和超时以明确分类。"""
    print("+ " + " ".join(command), flush=True)
    try:
        return subprocess.run(
            list(command), cwd=cwd or ROOT, timeout=timeout, check=False
        ).returncode
    except OSError:
        print(f"unavailable: 无法启动 {command[0]}，请检查安装和权限。", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print(f"timeout: {command[0]} 超过 {timeout} 秒，已停止。", file=sys.stderr)
        return 1


def run_sequence(commands: Sequence[Sequence[str]]) -> int:
    """前一步失败就停止，不能用后续命令的成功掩盖失败。"""
    for command in commands:
        result = run_command(command)
        if result:
            return result
    return 0


def record_blocked(reason: str) -> None:
    """把无法无人值守完成的环境操作记录到可恢复的仓库文件。"""
    path = ROOT / "docs" / "blocked" / "environment.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else "# 阻塞记录\n"
    if reason not in existing:
        stamp = datetime.now(UTC).isoformat()
        path.write_text(f"{existing}\n- {stamp} — {reason}\n", encoding="utf-8", newline="\n")


def test_path(value: str) -> str:
    """专项路径只允许仓库 tests 内的文件，不开放 pytest 任意参数透传。"""
    path = (ROOT / value).resolve()
    if not path.is_relative_to(ROOT / "tests") or path.suffix != ".py" or not path.is_file():
        raise argparse.ArgumentTypeError("专项测试必须是 tests/ 内的 Python 文件")
    return path.relative_to(ROOT).as_posix()


def pinned_cli() -> None:
    """测试用 .env 里固定的已验证 CLI（只读这一个键，PATH 上的新版本不在白名单）。"""
    from dotenv import dotenv_values

    value = dotenv_values(ROOT / ".env").get("TRAVEL_CLAUDE_CLI")
    if value and "TRAVEL_CLAUDE_CLI" not in os.environ:
        os.environ["TRAVEL_CLAUDE_CLI"] = value


def run_tests(paths: Sequence[str] = (), keyword: str | None = None) -> int:
    """每次测试使用新目录，避免用户终端与沙箱复用彼此无权限的 pytest 文件。"""
    parent = ROOT / ".cache" / "pytest-runs"
    try:
        parent.mkdir(parents=True, exist_ok=True)
        run_root = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    except OSError:
        print("unavailable: 无法创建测试临时目录，请检查项目目录写权限。", file=sys.stderr)
        return 1
    pinned_cli()
    previous = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(run_root)
    try:
        # 不变量：新建目录不复用旧现场；缓存也必须属于本次运行。
        return run_command(
            [
                sys.executable,
                "-m",
                "pytest",
                "-m",
                "not live",
                "-q",
                *paths,
                *(["-k", keyword] if keyword else []),
                "-o",
                f"cache_dir={run_root / 'cache'}",
            ],
            # GitHub 共享 runner 曾在进度到 100% 时触及 600 秒，留出 pytest 收尾时间。
            timeout=900 if os.environ.get("GITHUB_ACTIONS") == "true" else 600,
        )
    finally:
        if previous is None:
            os.environ.pop("PYTEST_DEBUG_TEMPROOT", None)
        else:
            os.environ["PYTEST_DEBUG_TEMPROOT"] = previous


def db_up() -> int:
    """先检查 Docker 引擎，未就绪时记录阻塞而不等待人工启动。"""
    # 不变量：引擎不可用时，不执行 compose up。
    if run_command(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15):
        record_blocked("dev db-up: Docker 引擎不可用；启动 Docker Desktop 后重试。")
        return 1
    return run_command(
        ["docker", "compose", "up", "-d", "--wait", "--wait-timeout", "60", "postgres"]
    )


def eval_dev(*, live: bool, suite: str = "legacy", case_ids: Sequence[str] = ()) -> int:
    """评测入口缺失时明确拒绝，不伪造结果；冻结集只跑dev划分且必须走数据库。"""
    if not (ROOT / "eval" / "v1v2" / "run.py").is_file():
        print("unavailable: 缺少 eval/v1v2/run.py，无法运行评测。", file=sys.stderr)
        return 1
    command = [sys.executable, "-m", "eval.v1v2.run", "--split", "dev"]
    if suite == "frozen":
        command.extend(["--suite", "frozen", "--database"])
    if live:
        command.append("--live")
    for case_id in case_ids:
        command.extend(["--case-id", case_id])
    # 冻结dev为20条真实模型案例，默认300秒外层预算不够。
    return run_command(command, timeout=7200 if live else 300)


def web(command: str, *, webpack: bool = False) -> int:
    pnpm = shutil.which("pnpm.cmd" if os.name == "nt" else "pnpm")
    if pnpm is None:
        print("unavailable: 需要Node24+和pnpm11，见apps/web/README.md", file=sys.stderr)
        return 1
    if command == "web-generate":
        result = run_command([sys.executable, "-m", "scripts.devtools.export_web_schema"])
        if result:
            return result
    actions = {
        "web-setup": [["install", "--frozen-lockfile"]],
        "web-generate": [["run", "generate"]],
        "web-format": [["run", "format"]],
        "web-check": [["run", name] for name in ("typecheck", "lint", "test", "build")],
        "web": [["run", "dev"]],
    }
    for action in actions[command]:
        # 本机 Turbopack 的 CSS 子进程可能起不来（首页500/build失败），显式改用 Webpack。
        if webpack and action in (["run", "build"], ["run", "dev"]):
            action = [*action, "--webpack"]
        result = run_command(
            [pnpm, *action], cwd=ROOT / "apps" / "web", timeout=None if command == "web" else 300
        )
        if result:
            return result
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """解析唯一开发命令并返回适合 CI 与 Git hook 的退出码。"""
    configure_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in (
        "setup",
        "check",
        "format",
        "db-up",
        "db-migrate",
        "doctor",
        "supplier",
        "web-setup",
        "web-generate",
        "web-format",
        "stack-up",
        "stack-status",
        "stack-down",
    ):
        commands.add_parser(name)
    web_check = commands.add_parser("web-check")
    web_check.add_argument("--webpack", action="store_true")
    web_dev = commands.add_parser("web")
    web_dev.add_argument(
        "--webpack", action="store_true", help="开发服务器改用 Webpack（Turbopack 起不来时）"
    )
    tests = commands.add_parser("test")
    tests.add_argument("--path", action="append", type=test_path, default=[])
    tests.add_argument("--keyword", help="只筛选测试名，live 门禁保持不变")
    api = commands.add_parser("api")
    api.add_argument("--live", action="store_true", help="显式允许已授权的真实模型消息")
    api.add_argument("--trace-cloud", action="store_true", help="显式上传脱敏 Trace")
    evaluation = commands.add_parser("eval-dev")
    evaluation.add_argument("--live", action="store_true", help="显式启用真实模型评测")
    evaluation.add_argument("--suite", choices=("legacy", "frozen"), default="legacy")
    evaluation.add_argument("--case-id", action="append", default=[])
    probe = commands.add_parser("probe-hotel-sort")
    probe.add_argument("--live", action="store_true", help="显式允许最多2次乐天请求核实排序")
    smoke = commands.add_parser("smoke-langfuse-linkage")
    smoke.add_argument("--live", action="store_true")
    smoke.add_argument("--trace-cloud", action="store_true")
    v2 = commands.add_parser("eval-v2")
    v2.add_argument("--live", action="store_true")
    v2.add_argument("--trace-cloud", action="store_true")
    v2.add_argument("--repeat", type=int, choices=range(1, 4), default=3)
    v2.add_argument("--case-id", action="append", default=[])
    memory = commands.add_parser("eval-memory")
    memory.add_argument("--live", action="store_true")
    memory.add_argument("--trace-cloud", action="store_true")
    memory.add_argument("--repeat", type=int, choices=range(1, 4), default=1)
    memory.add_argument("--case-id", action="append", default=[])
    simulator = commands.add_parser("eval-simulator")
    simulator.add_argument("--live", action="store_true")
    simulator.add_argument("--trace-cloud", action="store_true")
    simulator.add_argument("--repeat", type=int, choices=range(1, 4), default=3)
    simulator.add_argument("--case-id", action="append", default=[])
    feasibility = commands.add_parser("eval-v3-feasibility", help="离线核对题目的世界供给")
    feasibility.add_argument("--cases", type=Path, required=True)
    rules = commands.add_parser("eval-rules")
    rules.add_argument("--out", type=Path)
    capture_hotels = commands.add_parser("capture-phase2-hotels")
    capture_mode = capture_hotels.add_mutually_exclusive_group(required=True)
    capture_mode.add_argument("--live", action="store_true")
    capture_mode.add_argument("--assemble", action="store_true")
    for demand in ("weekday", "weekend", "event"):
        capture_hotels.add_argument(f"--{demand}")
    business = commands.add_parser("eval-business", help="固定题库审计、三次真实模型配对和复算")
    suite = business.add_mutually_exclusive_group()
    suite.add_argument("--pilot", action="store_true")
    suite.add_argument("--sample", action="store_true")
    mode = business.add_mutually_exclusive_group(required=True)
    mode.add_argument("--audit", action="store_true")
    for action in ("live", "resume", "report"):
        mode.add_argument(f"--{action}", metavar="RUN")
    v3 = commands.add_parser("eval-v3")
    v3_modes = v3.add_mutually_exclusive_group()
    v3_modes.add_argument("--live", action="store_true")
    v3_modes.add_argument("--local-model", action="store_true")
    v3.add_argument("--trace-cloud", action="store_true")
    v3.add_argument("--repeat", type=int, choices=range(1, 4), default=1)
    v3.add_argument("--case-id", action="append", default=[])
    v3.add_argument("--cases", type=Path)
    v3.add_argument("--split", choices=("reflection", "validation"))
    v3.add_argument("--holdout", type=Path)
    v3.add_argument("--private-world", type=Path)
    v3.add_argument(
        "--profile", choices=("human", "default", "relaxed", "a7-long"), default="human"
    )
    v3.add_argument("--max-cny", type=float)
    v3.add_argument("--resume", type=Path)
    v3.add_argument("--resume-force", action="store_true")
    v3.add_argument("--resume-after-provider-pause", action="store_true")
    v3.add_argument("--paid-stage")
    v3.add_argument("--paid-state", type=Path)
    v3.add_argument("--baseline-draft-gate", action="store_true")
    v3.add_argument("--no-judge", action="store_true")
    v3.add_argument("--judge-check", action="store_true")
    v3.add_argument("--variant", choices=("full", "no_skills"), default="full")
    v3.add_argument(
        "--skill-placement", choices=("layered", "all_inline", "model_load"), default="layered"
    )
    v3.add_argument("--disable-skill")
    v3.add_argument("--candidate-skills", type=Path)
    v3.add_argument("--record-reflection", action="store_true")
    evolution = commands.add_parser("eval-evolve", help="生成、重跑并审核两版 Skill 候选")
    evolution.add_argument("version", choices=("first", "guarded"))
    evolution.add_argument("arguments", nargs=argparse.REMAINDER)
    commands.add_parser("eval-walk-replay", help="离线生成并复核步行换馆候选，不改变线上策略")
    commands.add_parser("eval-edit-replay", help="离线对照改程查询顺序与反例，不调用模型")
    phase3 = commands.add_parser("eval-phase3", help="第三阶段反思回放、筛选与配对关卡")
    phase3.add_argument("arguments", nargs=argparse.REMAINDER)
    skills = commands.add_parser("eval-skill-health", help="离线统计已保存试验的 Skill 覆盖和触发")
    skills.add_argument("--trials", type=Path, required=True)
    skills.add_argument("--out", type=Path, required=True)
    ranking = commands.add_parser("eval-hotel-display", help="用已登记的公开展示配对复算酒店排序")
    ranking.add_argument("--results-root", type=Path, required=True)
    ranking.add_argument("--out", type=Path, required=True)
    commerce = commands.add_parser("eval-commerce-v2", help="离线复算第七批口味或政策证据")
    commerce.add_argument("analysis", choices=("taste", "policy"))
    commerce.add_argument("arguments", nargs=argparse.REMAINDER)
    calibration = commands.add_parser("eval-calibration")
    calibration.add_argument("results", type=Path, nargs="+")
    calibration.add_argument("--live", action="store_true")
    calibration.add_argument("--threshold", type=int, choices=range(1, 6), default=3)
    human_sheet = commands.add_parser("eval-human-sheet")
    human_sheet.add_argument("--out", type=Path)
    human_score = commands.add_parser("eval-human-score")
    human_score.add_argument("csv", type=Path)
    human_score.add_argument("references", type=Path)
    args, extra = parser.parse_known_args(argv)
    if extra:
        if args.command == "eval-v3-feasibility":
            parser.error("静态可行性检查只接受 --cases 参数。")
        parser.error("unrecognized arguments: " + " ".join(extra))
    python = sys.executable
    match args.command:
        case "setup":
            return run_sequence(
                [["uv", "sync", "--locked"], [python, "-m", "pre_commit", "install"]]
            )
        case "check":
            return run_sequence(
                [
                    [python, "-m", "ruff", "check", "."],
                    [python, "-m", "ruff", "format", "--check", "."],
                    *[
                        [python, "-m", "mypy", "--strict", "--platform", platform]
                        for platform in ("win32", "linux", "darwin")
                    ],
                    ["lint-imports"],
                    [python, "scripts/devtools/check_docs.py"],
                ]
            )
        case "format":
            return run_command([python, "-m", "ruff", "format", "."])
        case "test":
            # 不变量：dev test 总是排除 live，且不开放覆盖 marker 的透传参数。
            return run_tests(args.path, args.keyword)
        case "db-up":
            return db_up()
        case "db-migrate":
            return run_command(
                [
                    python,
                    "-m",
                    "alembic",
                    "-c",
                    "backend/persistence/alembic.ini",
                    "upgrade",
                    "head",
                ]
            )
        case "eval-dev":
            return eval_dev(live=args.live, suite=args.suite, case_ids=args.case_id)
        case "eval-memory":
            if args.trace_cloud and not args.live:
                return 2
            if not args.live:
                from eval.core.suites import load_suite

                cases, _ = load_suite(ROOT, "v2-memory", "dev")
                print(f"prepared: {len(cases)}记忆案例；未发模型调用，确定性不变量由专项测试验证")
                return 0
            command = [
                python,
                "-m",
                "eval.v1v2.run",
                "--suite",
                "v2-memory",
                "--database",
                "--repeat",
                str(args.repeat),
                "--max-attempts",
                "12",
                "--live",
            ]
            if args.trace_cloud:
                command.append("--trace-cloud")
            for case_id in args.case_id:
                command.extend(["--case-id", case_id])
            return run_command(command, timeout=7200)
        case "eval-simulator":
            if args.trace_cloud and not args.live:
                return 2
            command = [python, "-m", "eval.simulator.run", "--repeat", str(args.repeat)]
            if args.live:
                command.append("--live")
            if args.trace_cloud:
                command.append("--trace-cloud")
            for case_id in args.case_id:
                command.extend(["--case-id", case_id])
            return run_command(command, timeout=14400)
        case "eval-v3-feasibility":
            # 这个入口的输入路径和异常上下文不写入命令日志。
            try:
                path = args.cases.resolve()
                result = subprocess.run(
                    [python, "-m", "eval.v3.feasibility", str(path)],
                    cwd=ROOT,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    check=False,
                )
                if result.returncode in (0, 1):
                    return result.returncode
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass
            print("静态可行性检查输入无效或未能完成。", file=sys.stderr)
            return 2
        case "eval-rules":
            command = [python, "-m", "eval.rules.report"]
            if args.out:
                command.extend(["--out", str(args.out)])
            return run_command(command, timeout=60)
        case "capture-phase2-hotels":
            command = [python, "-m", "scripts.live.capture_phase2_hotels"]
            command.append("--assemble" if args.assemble else "--live")
            for demand in ("weekday", "weekend", "event"):
                if day := getattr(args, demand):
                    command.extend([f"--{demand}", day])
            return run_command(command)
        case "eval-business":
            command = [python, "-m", "scripts.live.business"]
            if args.pilot:
                command.append("--pilot")
            if args.sample:
                command.append("--sample")
            if args.audit:
                command.append("--audit")
            elif args.report:
                command.extend(["--report", args.report])
            else:
                command.extend(["--resume" if args.resume else "--live", args.resume or args.live])
            return run_command(command, timeout=None)
        case "eval-v3":
            if (args.trace_cloud and not args.live) or (args.judge_check and not args.live):
                return 2
            command = [
                python,
                "-m",
                "eval.v3.run",
                "--repeat",
                str(args.repeat),
                "--profile",
                args.profile,
            ]
            if args.live:
                command.append("--live")
            if args.local_model:
                command.append("--local-model")
            if args.trace_cloud:
                command.append("--trace-cloud")
            if args.cases:
                command.extend(["--cases", str(args.cases)])
            if args.split:
                command.extend(["--split", args.split])
            if args.holdout:
                command.extend(["--holdout", str(args.holdout)])
            if args.private_world:
                command.extend(["--private-world", str(args.private_world)])
            if args.variant != "full":
                command.extend(["--variant", args.variant])
            if args.skill_placement != "layered":
                command.extend(["--skill-placement", args.skill_placement])
            if args.disable_skill:
                command.extend(["--disable-skill", args.disable_skill])
            if args.record_reflection:
                command.append("--record-reflection")
            if args.candidate_skills:
                command.extend(["--candidate-skills", str(args.candidate_skills)])
            if args.max_cny is not None:
                command.extend(["--max-cny", str(args.max_cny)])
            if args.resume:
                command.extend(["--resume", str(args.resume)])
            if args.resume_force:
                command.append("--resume-force")
            if args.resume_after_provider_pause:
                command.append("--resume-after-provider-pause")
            if args.paid_stage:
                command.extend(["--paid-stage", args.paid_stage])
            if args.paid_state:
                command.extend(["--paid-state", str(args.paid_state)])
            if args.baseline_draft_gate:
                command.append("--baseline-draft-gate")
            if args.no_judge:
                command.append("--no-judge")
            if args.judge_check:
                command.append("--judge-check")
            for case_id in args.case_id:
                command.extend(["--case-id", case_id])
            return run_command(command, timeout=None if args.paid_stage else 14400)
        case "eval-evolve":
            return run_command(
                [python, "-m", "eval.evolve.cli", args.version, *args.arguments],
                timeout=14400,
            )
        case "eval-walk-replay":
            return run_command([python, "-m", "eval.evolve.walk_report"])
        case "eval-edit-replay":
            return run_command([python, "-m", "eval.evolve.edit_replay"])
        case "eval-phase3":
            return run_command([python, "-m", "eval.v3.phase3_gates", *args.arguments])
        case "eval-skill-health":
            return run_command(
                [
                    python,
                    "-m",
                    "eval.v3.skill_health",
                    "--trials",
                    str(args.trials),
                    "--out",
                    str(args.out),
                ]
            )
        case "eval-hotel-display":
            return run_command(
                [
                    python,
                    "-m",
                    "eval.commerce.display_replay",
                    "--results-root",
                    str(args.results_root),
                    "--out",
                    str(args.out),
                ]
            )
        case "eval-commerce-v2":
            modules = {"taste": "eval.commerce.calibration_v2", "policy": "eval.commerce.policy_v2"}
            return run_command(
                [python, "-m", modules[args.analysis], *args.arguments],
                timeout=3600,
            )
        case "eval-calibration":
            command = [
                python,
                "-m",
                "eval.judging.calibration",
                *[str(p) for p in args.results],
                "--threshold",
                str(args.threshold),
            ]
            if args.live:
                command.append("--live")
            return run_command(command, timeout=7200)
        case "eval-human-sheet":
            command = [python, "-m", "eval.judging.human_sheet"]
            if args.out:
                command.extend(["--out", str(args.out)])
            return run_command(command)
        case "eval-human-score":
            return run_command(
                [
                    python,
                    "-m",
                    "eval.judging.calibration",
                    "score",
                    str(args.csv),
                    str(args.references),
                ]
            )
        case "eval-v2":
            if args.trace_cloud and not args.live:
                return 2
            command = [
                python,
                "-m",
                "eval.v1v2.run",
                "--suite",
                "v2",
                "--database",
                "--repeat",
                str(args.repeat),
                "--max-attempts",
                "12",
            ]
            if args.live:
                command.append("--live")
            if args.trace_cloud:
                command.append("--trace-cloud")
            for case_id in args.case_id:
                command.extend(["--case-id", case_id])
            return run_command(command, timeout=7200 if args.live else 600)
        case "probe-hotel-sort":
            if not args.live:
                print("需要显式 --live；未发请求。", file=sys.stderr)
                return 2
            return run_command([python, "-m", "scripts.live.probe_hotel_sort", "--live"])
        case "smoke-langfuse-linkage":
            if not (args.live and args.trace_cloud):
                print("需要显式 --live --trace-cloud；未发请求。", file=sys.stderr)
                return 2
            return run_command(
                [python, "-m", "scripts.live.smoke_langfuse_linkage", "--live", "--trace-cloud"]
            )
        case "api":
            command = [python, "-m", "backend.server"]
            if args.live:
                command.append("--live")
            if args.trace_cloud:
                command.append("--trace-cloud")
            return run_command(command, timeout=None)
        case "doctor":
            return run_command([python, "-m", "scripts.devtools.doctor"])
        case "supplier":
            return run_command([python, "-m", "mock_supplier.server"], timeout=None)
        case "web" | "web-setup" | "web-check" | "web-generate" | "web-format":
            return web(args.command, webpack=getattr(args, "webpack", False))
        case "stack-up" | "stack-status" | "stack-down":
            return run_command([python, "-m", "scripts.demo.stack", args.command], timeout=None)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
