"""独立核对合成初稿。每条来源的三份排程保留顺序，绝不改真实会话的判分。"""

from eval.evolve.draft_recovery import report
from eval.evolve.walk_world import development
from scripts.devtools.rsi_pairs import Row, counts
from scripts.live.historical_report import summarize

type Outcomes = dict[str, list[bool]]
BUDGET = {
    "off": 0,
    "widest": 1,
    "direct": 1,
    "raw": 1,
    "rsi": 1,
    "direct_two": 2,
    "raw_two": 2,
    "rsi_two": 2,
}


def check_arm(row: Row, expected: set[str], limit: int) -> None:
    outcomes = row["outcomes"]
    if (
        not expected
        or outcomes.keys() != expected
        or any(
            len(bits) != 3 or any(type(v) is not bool for v in bits) for bits in outcomes.values()
        )
    ):
        raise ValueError("合成初稿的来源或逐次结果不完整")
    wins = {key: sum(bits) for key, bits in outcomes.items()}
    stats = counts(wins)
    checks = dict(
        wins=wins,
        journeys=len(expected),
        trials=stats["sessions"],
        hits=len(expected) - stats["by_wins"][0],
        success=stats["success"],
        stable=stats["stable"],
        **{k: stats[k] for k in ("pass_at_1", "pass_at_3", "pass_power_3")},
    )
    if any(row[key] != value for key, value in checks.items()):
        raise ValueError("逐次结果与汇总不符")
    if type(row["queries"]) is not int or not 0 <= row["queries"] <= limit * stats["sessions"]:
        raise ValueError("超出路线查询预算")


def changes(a: Outcomes, b: Outcomes, *, intervals: bool = False) -> Row:
    if a.keys() != b.keys() or not a:
        raise ValueError("两臂来源不匹配")
    gained: list[tuple[str, int]] = []
    lost: list[tuple[str, int]] = []
    for key in sorted(a):
        for i, (left, right) in enumerate(zip(a[key], b[key], strict=True), 1):
            if left != right:
                (gained if right else lost).append((key, i))
    scores = [counts({k: sum(v) for k, v in arm.items()}) for arm in (a, b)]
    metrics = ("pass_at_1", "pass_at_3", "pass_power_3")
    result: Row = dict(
        gained=gained,
        lost=lost,
        delta={f"{k}_pp": 100 * (scores[1][k] - scores[0][k]) for k in metrics},
    )
    if intervals:
        # 沿用真实评估的配对统计，按来源整体抽样，不能把三个时刻当作三名用户。
        rows = [
            dict(arm=arm, case_id=k, success=passed)
            for arm, source in (("direct", a), ("rsi", b))
            for k, flags in source.items()
            for passed in flags
        ]
        rates = summarize(rows, "success", ("direct", "rsi"))
        result["interval_95_pp"] = {
            ("pass_at_1" if name == "single" else name): [
                100 * metric["paired_delta_95"][key] for key in ("low", "high")
            ]
            for name, metric in rates.items()
        }
    return result


def audit_drafts() -> Row:
    """原始输出先对账，再汇总公开结果。生成器全部来源必须恰好各用一次。"""
    data: Row = report()
    if data["scope"] != "synthetic_pre_stage_recovery":
        raise ValueError("试验范围不符")
    source = [f"walk-{c.scene.seed}" for c in development()]
    half = len(source) // 2
    if len(source) != len(set(source)):
        raise ValueError("合成来源重复")
    result: Row = dict(scope=data["scope"], search=data["search"], decision="offline_only")
    for split, expected in (("reflection", source[:half]), ("validation", source[half:])):
        arms = data[split]
        if arms.keys() != BUDGET.keys():
            raise ValueError("缺少等预算对照")
        for name, limit in BUDGET.items():
            check_arm(arms[name], set(expected), limit)
        if data["search"]["fallback"] and any(
            arms["rsi" + suffix] != arms["direct" + suffix] for suffix in ("", "_two")
        ):
            raise ValueError("回退声明与逐次结果不符")
        direct = arms["direct"]["outcomes"]
        twice = arms["direct_two"]["outcomes"]
        raw = arms["raw"]["outcomes"]
        selected = arms["rsi"]["outcomes"]
        candidate = changes(direct, raw, intervals=split == "validation")
        result[split] = dict(
            arms={
                k: {name: v for name, v in r.items() if name not in {"wins", "outcomes"}}
                for k, r in arms.items()
            },
            proposed_one_query=candidate,
            proposed_two_queries=changes(twice, arms["raw_two"]["outcomes"]),
            one_query=candidate if selected == raw else changes(direct, selected),
            two_queries=changes(twice, arms["rsi_two"]["outcomes"]),
            extra_query=changes(direct, twice, intervals=split == "validation"),
        )
    return result
