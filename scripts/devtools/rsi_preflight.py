"""默认复核 P-365 同题前后结果。历史诊断和合成专项仅在显式指定时运行。"""

import argparse
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-local", action="store_true", help="需原机器私有回执，新检出请省略"
    )
    parser.add_argument("--reflection-archive", type=Path, help="只接受已登记的 P3-B1 反思归档")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--diagnose", action="store_true", help="附加反思区搜索轮次、同行覆盖与整程剩余检查"
    )
    mode.add_argument("--legacy-comparison", action="store_true", help="仅复算旧版离线对照")
    mode.add_argument(
        "--registration", action="store_true", help="两组复核，另在临时评测库复演登记与暂存"
    )
    mode.add_argument(
        "--intent-delivery", action="store_true", help="临时数据库中各复演一次退役旅程"
    )
    mode.add_argument(
        "--delivery-gaps", action="store_true", help="复算退役旅程的交付缺口与干预范围"
    )
    mode.add_argument(
        "--known-regression", action="store_true", help="原十二条完整旅程单次开发回归与实际费用"
    )
    mode.add_argument("--route-feedback", action="store_true", help="首轮选路失败后的授权与预算")
    mode.add_argument("--route-choice", action="store_true", help="仅合成路网的等上限两段选路")
    mode.add_argument(
        "--stability-goal", action="store_true", help="历史 P-361 目标复核，非最新整程结果"
    )
    mode.add_argument("--outcomes", action="store_true", help="同批原判、交付口径及两层离线候选")
    mode.add_argument("--sample-review", action="store_true", help="复核一次开发采集与排程候选")
    mode.add_argument("--delivery", action="store_true", help="隔离库运行完整开发脚本与已展示反例")
    mode.add_argument("--history", action="store_true", help="仅复现 P-351 已封存的历史诊断")
    mode.add_argument(
        "--triplets", action="store_true", help="仅复现 P-356 已封存的三次得失和补站实验"
    )
    mode.add_argument(
        "--stage-replay", action="store_true", help="在隔离 PostgreSQL 评测库核对京都初稿前后回放"
    )
    mode.add_argument("--repair", action="store_true", help="复核原系统、整场失败与同预算补写对照")
    mode.add_argument("--draft", action="store_true", help="附加初次暂存前的合成排程与等预算对照")
    mode.add_argument("--stability", action="store_true", help="附加已授权临时改线的三份全过对照")
    mode.add_argument("--case", help="显示一条已退役旅程，例如 biz-plan-001")
    args = parser.parse_args()
    if args.reflection_archive and not (args.verify_local and args.delivery):
        parser.error("排程归档只随 --delivery --verify-local 核验")
    try:
        if args.delivery_gaps:
            from scripts.devtools.rsi_delivery_gaps import report as gap_report

            report = gap_report(verify_local=args.verify_local)
        elif args.intent_delivery:
            from scripts.devtools.rsi_intent_delivery import audit as intent_audit
            from scripts.devtools.rsi_stage_sample import run_sample

            report = run_sample(intent_audit)
        elif args.route_feedback:
            from scripts.devtools.rsi_route_feedback import report as feedback_report

            report = feedback_report()
        elif args.route_choice:
            from scripts.devtools.rsi_routes import report as route_report

            report = route_report()
        elif args.stability_goal:
            from scripts.devtools.rsi_outcomes import stability_report

            report = stability_report(verify_local=args.verify_local)
        elif args.outcomes:
            from scripts.devtools.rsi_outcomes import comparison_report

            report = comparison_report(verify_local=args.verify_local)
        elif args.sample_review:
            from scripts.devtools.rsi_sample_review import EVIDENCE, review

            report = (
                review()
                if args.verify_local
                else json.loads((EVIDENCE / "rsi-development8.json").read_bytes())
            )
        elif args.triplets or args.stage_replay:
            from scripts.devtools.rsi_triplets import triplets

            report = triplets(verify_local=args.verify_local)
            if args.stage_replay:
                from scripts.devtools.rsi_stage_sample import run_sample

                report["fixture_replay"] = run_sample()
        elif args.repair:
            from scripts.devtools.rsi_benchmark import benchmark
            from scripts.devtools.rsi_pairs import audit
            from scripts.devtools.rsi_repair import inspect_repair

            source = audit(verify_local=args.verify_local)
            report = inspect_repair(
                benchmark(source, verify_local=args.verify_local), verify_local=args.verify_local
            )
        elif args.history or args.draft or args.stability or args.case is not None:
            from scripts.devtools.rsi_legacy_preflight import experiment

            report = experiment(verify_local=args.verify_local, case_id=args.case)
        elif args.registration or args.delivery or args.legacy_comparison:
            from scripts.devtools.rsi_comparison import comparison

            report = comparison(
                verify_local=args.verify_local,
                check_registration=args.registration,
                check_delivery=args.delivery,
            )
        else:
            from scripts.devtools.rsi_regression_review import latest

            report = latest(verify_local=args.verify_local, diagnose=args.diagnose)
        if args.reflection_archive:
            from scripts.devtools.rsi_coverage import scheduling_reflection

            report["scheduling_reflection"] = scheduling_reflection(args.reflection_archive)
        if args.draft:
            from scripts.devtools.rsi_drafts import audit_drafts

            report["synthetic_drafts"] = audit_drafts()
        if args.stability:
            from scripts.devtools.rsi_stability import audit_stability

            report["synthetic_stability"] = audit_stability()
    except FileNotFoundError as error:
        name = Path(error.filename).name if error.filename else "未知文件"
        parser.error(f"缺少复核文件 {name}，请检查分支及所选复核选项。")
    except ValueError as error:
        parser.error(str(error))
    if args.case:
        from scripts.devtools.rsi_legacy_preflight import explain

        print(explain(report))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["blocks"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
