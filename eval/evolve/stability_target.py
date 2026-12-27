"""只分析成对的三次结果。目标绝不改变单场判据、样本、预算或发布权限。"""

from collections.abc import Mapping, Sequence
from typing import Any

from eval.evolve.feedback_loop import gate

type Triplets = Mapping[str, Sequence[bool]]


def requirements(n: int) -> tuple[int, int, int]:
    """按精确分数向上取整。单次至少 22/36，覆盖至少 10/12，全过至少 65%。"""
    if n < 1:
        raise ValueError("缺少旅程")
    covered = (10 * n + 11) // 12
    stable = (65 * n + 99) // 100
    return max((22 * 3 * n + 35) // 36, covered + 2 * stable), covered, stable


def minimum_wins(wins: Sequence[int]) -> int:
    """保持所有已有成功。先把最接近三胜的补齐，再补覆盖和单场差额。"""
    total, covered, stable = requirements(len(wins))
    if any(type(w) is not int or not 0 <= w <= 3 for w in wins):
        raise ValueError("每条旅程的通过次数应在 0 到 3 之间")
    best = sorted(wins, reverse=True)
    upgrades = 3 * stable - sum(best[:stable])
    extra_hits = max(0, covered - max(stable, sum(w > 0 for w in best)))
    return max(total - sum(best), upgrades + extra_hits)


def assess(before: Triplets, after: Triplets) -> dict[str, Any]:
    """度量达标和逐条退化分开报告。样本是否足够独立、可发布需另行核实。"""
    if not before or before.keys() != after.keys():
        raise ValueError("需要两个版本同一批旅程")
    blocks = gate(before, after)
    # gate 已检查每条三个布尔结果。
    total, covered, stable = requirements(len(after))
    wins = [sum(seq) for seq in after.values()]
    missing = []
    if 36 * sum(wins) < 22 * 3 * len(after):
        missing.append("single_floor")
    if sum(w > 0 for w in wins) < covered:
        missing.append("coverage_floor")
    if wins.count(3) < stable:
        missing.append("stability_floor")
    return dict(
        required=dict(success=total, covered=covered, stable=stable),
        minimum_extra_successes=minimum_wins(wins),
        meets_rates=not missing,
        blocks=[*missing, *blocks],
    )
