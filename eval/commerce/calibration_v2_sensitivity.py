"""在原商业结果行上挪动口味参数，保留已冻结的业务规则与政策。"""

import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from statistics import mean, median
from typing import Any

from eval.commerce.parameters import Registry, load_parameters
from eval.commerce.score import rescore
from eval.core.paired import stability

ROLES = ("baseline", "first", "guarded")
PAIRS = (("first", "baseline"), ("guarded", "baseline"), ("first", "guarded"))


def _public_sheets(run: Path, frozen: Registry) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    metadata = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    if metadata.get("case_split") != "validation":
        raise ValueError("商业敏感度只接受公开验证运行")
    sheets: dict[str, dict[str, Any]] = {}
    counts: Counter[str] = Counter()
    with (run / "trials.jsonl").open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            item = row.get("commerce")
            case = row["case_id"]
            if (
                not isinstance(item, dict)
                or item.get("parameter_version") != frozen.version
                or not isinstance(item.get("groups"), list)
                or case in sheets
                or row.get("repeat") != 1
                or row.get("infra_error") is not None
            ):
                raise ValueError("公开验证行缺原商业明细，或与冻结口径不符")
            if not math.isclose(
                rescore(item, frozen), item["total_jpy"], rel_tol=1e-9, abs_tol=1e-10
            ):
                raise ValueError("原冻结参数重算结果不符，拒绝替换商业期望分")
            has_display = bool(row.get("hotel_presentations"))
            if item["groups"] and not has_display:
                raise ValueError("可重算酒店组没有展示记录")
            counts["rows"] += 1
            counts["rows_with_hotel_presentations"] += has_display
            counts["rows_without_hotel_presentations"] += not has_display
            counts["rows_with_rescorable_hotel_groups"] += bool(item["groups"])
            counts["rows_with_recorded_hard_zero"] += not item["groups"] and bool(
                item["violations"]
            )
            counts["rows_with_recorded_empty_group"] += (
                not item["groups"] and not item["violations"]
            )
            sheets[case] = item
    if len(sheets) != 60:
        raise ValueError("商业敏感度需要每版完整 60 道公开验证题")
    return sheets, dict(counts)


def _version_means(
    sheets: Mapping[str, Mapping[str, dict[str, Any]]], registry: Registry
) -> dict[str, float]:
    return {
        role: mean(rescore(items[key], registry) for key in sorted(items))
        for role, items in sheets.items()
    }


def _sign(value: float) -> int:
    return (value > 0) - (value < 0)


def replay(runs: Sequence[Path], platform: Sequence[Registry]) -> dict[str, Any]:
    if not platform:
        raise ValueError("商业敏感度需要实际抽样候选")
    frozen = load_parameters()
    inputs: dict[str, dict[str, dict[str, Any]]] = {}
    coverage = {}
    for role, run in zip(ROLES, runs, strict=True):
        inputs[role], coverage[role] = _public_sheets(run, frozen)
    exact_cases = inputs["baseline"].keys()
    if any(rows.keys() != exact_cases for rows in inputs.values()):
        raise ValueError("三个版本的验证题无法按原题号匹配")

    reference = _version_means(inputs, frozen)
    recalculated = [
        _version_means(inputs, row.model_copy(update={"policy": frozen.policy})) for row in platform
    ]
    comparisons = {}
    for after, before in PAIRS:
        delta = reference[after] - reference[before]
        candidate_deltas = [entry[after] - entry[before] for entry in recalculated]
        agreement, stable = stability(delta, candidate_deltas)
        comparisons[f"{after}_minus_{before}"] = {
            "frozen_jpy": delta,
            "frozen_sign": _sign(delta),
            "same_sign_fraction": agreement,
            "same_sign_count": sum(_sign(value) == _sign(delta) for value in candidate_deltas),
            "settings": len(platform),
            "meets_90_percent": stable,
            "min_jpy": min(candidate_deltas),
            "median_jpy": median(candidate_deltas),
            "max_jpy": max(candidate_deltas),
        }
    return {
        "frozen_version": frozen.version,
        "frozen_mean_jpy": reference,
        "runs": dict(zip(ROLES, (path.name for path in runs), strict=True)),
        "coverage": coverage,
        "comparisons": comparisons,
    }
