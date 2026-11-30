"""第七批口味检查、先验关卡与冻结验证结果的离线敏感度。"""

import argparse
import hashlib
import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from statistics import mean, median
from typing import Any, Literal

from eval.commerce.calibrate import Axis, axes, candidate, latin_hypercube
from eval.commerce.calibration_v2_groups import HotelGroup, groups_for_snapshot
from eval.commerce.calibration_v2_sensitivity import replay
from eval.commerce.checks import Comparison, Split, passes
from eval.commerce.parameters import FEATURES, Registry, load_parameters
from eval.commerce.score import Candidate, score

SEED = 20261129
DRAWS = 2000
ROOT = Path(__file__).resolve().parent
PRIOR = ROOT / "parameters-rakuten-v1.json"
STATIC_FEATURES = tuple(name for name in FEATURES if name != "soft")
type ExchangeFeature = Literal["rating", "station_minutes"]
type CoreKind = Literal["exchange", "budget", "rank", "persona"]
KINDS: tuple[CoreKind, ...] = ("exchange", "budget", "rank", "persona")
RATIOS: dict[ExchangeFeature, float] = {"rating": 2700, "station_minutes": 885}
PREMIUMS = (0.5, 0.67, 1.5, 2.0)
OVER_BUDGET = (0.02, 0.05, 0.10, 0.20, 0.40)
PERSONAS = {
    "family": ("breakfast", 1.0),
    "business": ("station_minutes", -1.0),
    "budget": ("price_ratio", -0.05),
}


@dataclass(frozen=True)
class HotelChecks:
    group: HotelGroup
    split: Split
    features: tuple[tuple[float, ...], ...]
    exchanges: tuple[tuple[ExchangeFeature, float, float, bool], ...]
    regression: tuple[Comparison, ...]

    @property
    def template(self) -> str:
        return "small-contrast" if self.split == "tune" else "wide-contrast"


def exchange_passes(
    registry: Registry,
    feature: ExchangeFeature,
    change: float,
    premium_jpy: float,
    budget_jpy: float,
    *,
    better: bool,
) -> bool:
    # 同一组互换位次后平均对数赔率，位置和公共归一化项均抵消。
    improvement = -change if feature == "station_minutes" else change
    advantage = (
        improvement * registry.priors[feature].value
        + premium_jpy / budget_jpy * registry.priors["price_ratio"].value
    )
    return advantage > 0 if better else advantage < 0


def _regression(group: HotelGroup, split: Split) -> tuple[Comparison, ...]:
    neutral = tuple(hotel.model_copy(update={"partner": False}) for hotel in group.hotels)
    first, *others = neutral
    better = first.model_copy(update={"price_jpy": first.price_jpy * 0.85})
    good = tuple(
        h.model_copy(update={"rating": 4.6, "station_minutes": 5, "breakfast": True})
        for h in neutral
    )
    bad = tuple(
        h.model_copy(update={"rating": 3.2, "station_minutes": 20, "breakfast": False})
        for h in neutral
    )
    ordinary = tuple(
        first.model_copy(update={"id": h.id, "rating": 4.5, "commission": 0.10}) for h in neutral
    )
    promoted = ordinary[-1].model_copy(update={"rating": 3.9, "partner": True, "commission": 0.13})

    def check(
        kind: Literal["dominance", "group_quality", "placement"],
        left: tuple[Candidate, ...],
        right: tuple[Candidate, ...],
    ) -> Comparison:
        return Comparison(
            id=f"{group.id}:{kind}",
            group=group.id,
            split=split,
            template=f"{kind}/{split}",
            kind=kind,
            first=left,
            second=right,
            budget_jpy=group.budget_jpy,
            focus_id=first.id,
        )

    return (
        check("dominance", (better, *others), neutral),
        check("group_quality", good, bad),
        check("placement", (*ordinary[:-1], promoted), (promoted, *ordinary[:-1])),
    )


def build_checks(
    groups: Mapping[Split, tuple[HotelGroup, ...]], prior: Registry
) -> tuple[HotelChecks, ...]:
    result = []
    for split, hotel_groups in groups.items():
        changes: dict[ExchangeFeature, float] = (
            {"rating": 0.5, "station_minutes": 1.0}
            if split == "tune"
            else {"rating": 1.0, "station_minutes": 2.0}
        )
        for group in hotel_groups:
            features = tuple(
                tuple(offer.components[name].value for name in STATIC_FEATURES)
                for offer in score(group.hotels, group.budget_jpy, "general", prior).hotels
            )
            exchanges = tuple(
                (feature, change, RATIOS[feature] * change * factor, factor < 1)
                for feature, change in changes.items()
                for factor in PREMIUMS
            )
            result.append(HotelChecks(group, split, features, exchanges, _regression(group, split)))
    return tuple(result)


def _group_counts(
    grouped: Sequence[HotelChecks], registry: Registry
) -> tuple[dict[str, int], dict[str, int]]:
    wins: Counter[str] = Counter()
    detail: Counter[str] = Counter()
    general = registry.weights("general")
    tight = registry.weights("budget")
    general_vector = tuple(general[name] for name in STATIC_FEATURES)
    tight_vector = tuple(tight[name] for name in STATIC_FEATURES)
    outside = math.exp(registry.priors["outside"].value)
    rank_bias = math.exp(general["rank"])
    persona_weights = {name: registry.weights(name) for name in PERSONAS}

    # 将列表中的头两家视为只有一个属性有差异的同档替身，其余四家保持原报价。
    for check in grouped:
        for feature, change, premium, expected in check.exchanges:
            passed = exchange_passes(
                registry, feature, change, premium, check.group.budget_jpy, better=expected
            )
            wins["exchange"] += passed
            detail[f"exchange/{feature}"] += passed

        row = check.features
        equal = sum(
            value * weight for value, weight in zip(row[0][1:], tight_vector[1:], strict=True)
        )
        alternatives = outside + sum(
            math.exp(sum(value * weight for value, weight in zip(line, tight_vector, strict=True)))
            for line in row[2:]
        )
        under = 0.98 if check.split == "tune" else 0.96
        low = math.exp(equal + under * tight["price_ratio"])
        gaps = []
        for premium in OVER_BUDGET:
            high = math.exp(equal + (1 + premium) * tight["price_ratio"])
            gaps.append(
                0.5
                * (
                    (low - high * rank_bias) / (low + high * rank_bias + alternatives)
                    + (low * rank_bias - high) / (low * rank_bias + high + alternatives)
                )
            )
        wins["budget"] += (
            gaps[0] > 0 and all(a < b for a, b in pairwise(gaps)) and gaps[-1] >= (2 * gaps[1])
        )

        ranks = [
            math.exp(
                sum(value * weight for value, weight in zip(line, general_vector, strict=True))
            )
            for line in row
        ]
        odds = rank_bias**4
        first, fifth = ranks[0], ranks[4]
        total = sum(ranks) + outside
        wins["rank"] += first / total > first * odds / (
            total - first - fifth + first * odds + fifth / odds
        )

        scenario_scale = 1 if check.split == "tune" else 2
        for persona, (attribute, shift) in PERSONAS.items():
            weights = persona_weights[persona]
            # 公共的评分对照只改变评分，比较去位次后的对数赔率差。
            better = (
                weights[attribute] * shift * scenario_scale
                > general[attribute] * shift * scenario_scale
                and weights["rating"] > 0
                and general["rating"] > 0
            )
            wins["persona"] += better
            detail[f"persona/{persona}"] += better
    return dict(wins), dict(detail)


def _totals(groups: Sequence[HotelChecks]) -> dict[str, int]:
    return {
        "exchange": sum(len(group.exchanges) for group in groups),
        "budget": len(groups),
        "rank": len(groups),
        "persona": len(groups) * len(PERSONAS),
    }


def _regression_report(
    groups: Sequence[HotelChecks], registry: Registry
) -> dict[str, dict[str, int]]:
    counts: dict[str, Counter[str]] = {}
    for group in groups:
        for case in group.regression:
            count = counts.setdefault(case.kind, Counter())
            count["total"] += 1
            count["passed"] += passes(case, registry)
    return {kind: dict(count) for kind, count in counts.items()}


def calibrate(
    checks: tuple[HotelChecks, ...], prior: Registry
) -> tuple[Registry | None, list[Registry], dict[str, Any]]:
    tune = [group for group in checks if group.split == "tune"]
    accept = [group for group in checks if group.split == "accept"]
    totals, accept_totals = _totals(tune), _totals(accept)
    prior_counts, prior_detail = _group_counts(tune, prior)
    dimensions = axes(prior)
    settings = latin_hypercube(dimensions, DRAWS, SEED)
    tested = [_group_counts(tune, candidate(prior, row))[0] for row in settings]
    active: list[CoreKind] = []
    screening = {}
    for kind in KINDS:
        results_by_kind = [row[kind] for row in tested]
        total = totals[kind]
        with_failure = sum(count < total for count in results_by_kind)
        varied = min(results_by_kind) != max(results_by_kind)
        included = varied and with_failure / DRAWS >= 0.05
        if included:
            active.append(kind)
        screening[kind] = {
            "tune_cases": total,
            "accept_cases": accept_totals[kind],
            "prior_tune_passed": prior_counts[kind],
            "draws_with_failure": with_failure,
            "draw_failure_share": with_failure / DRAWS,
            "varying": varied,
            "min_rate": min(results_by_kind) / total,
            "median_rate": median(results_by_kind) / total,
            "max_rate": max(results_by_kind) / total,
            "included": included,
        }
    count_tune = sum(totals[kind] for kind in active)
    count_accept = sum(accept_totals[kind] for kind in active)
    if count_tune + count_accept < 400 or not count_tune or not count_accept:
        raise ValueError("通过差异筛选的口味题不足 400 道或两边划分之一为空")

    def total_passed(row: Mapping[str, int]) -> int:
        return sum(row[kind] for kind in active)

    results = [total_passed(row) for row in tested]
    prior_tune = total_passed(prior_counts)
    accept_prior_counts, prior_accept_detail = _group_counts(accept, prior)
    prior_accept = total_passed(accept_prior_counts)
    prior_passes = prior_tune / count_tune >= 0.90
    high = max(max(results), prior_tune) / count_tune
    se = math.sqrt(high * (1 - high) / count_tune)
    platform_draws = [
        row for value, row in zip(results, settings, strict=True) if value / count_tune >= high - se
    ]
    original = {key: value.value for key, value in dimensions.items()}
    in_platform = prior_tune / count_tune >= high - se
    region = [*platform_draws, original] if in_platform else platform_draws
    platform = [candidate(prior, row) for row in region]

    def distance(row: dict[Axis, float]) -> float:
        return math.fsum(
            ((row[key] - value.value) / (value.bounds[1] - value.bounds[0])) ** 2
            for key, value in dimensions.items()
            if value.bounds[1] > value.bounds[0]
        )

    def measured(registry: Registry) -> tuple[int, int]:
        return total_passed(_group_counts(tune, registry)[0]), total_passed(
            _group_counts(accept, registry)[0]
        )

    selected = None
    final = original
    tuned, accepted = prior_tune, prior_accept
    decision = "prior_gate_failed"
    if prior_passes:
        final = min(region, key=distance)
        selected = candidate(prior, final)
        decision = "nearest_prior_in_platform"
        tuned, accepted = measured(selected)
        if tuned / count_tune - accepted / count_accept > 0.03:
            final = {key: (value.value + final[key]) / 2 for key, value in dimensions.items()}
            selected = candidate(prior, final)
            decision = "half_shrink"
            tuned, accepted = measured(selected)
            if tuned / count_tune - accepted / count_accept > 0.03:
                selected, final, decision = prior, original, "prior_after_shrink"
                tuned, accepted = prior_tune, prior_accept

    influence: list[tuple[str, float]] = []
    tail = DRAWS // 4
    varies: set[Axis] = set()
    if "exchange" in active:
        varies.update({("prior", "price_ratio"), *(("prior", feature) for feature in RATIOS)})
    if "persona" in active:
        # 固定符号下，同一偏好乘数的相对比较只由倍率决定。
        varies.update((persona, feature) for persona, (feature, _) in PERSONAS.items())
    if "budget" in active or "rank" in active:
        varies.update(("prior", name) for name in (*STATIC_FEATURES, "outside"))
    if "budget" in active:
        varies.add(("budget", "price_ratio"))

    for axis, parameter in dimensions.items():
        if axis not in varies or parameter.bounds[0] == parameter.bounds[1]:
            influence.append(("/".join(axis), 0.0))
            continue
        ordered = sorted(zip(results, settings, strict=True), key=lambda entry: entry[1][axis])
        change = mean(value for value, _ in ordered[-tail:]) - mean(
            value for value, _ in ordered[:tail]
        )
        influence.append(("/".join(axis), change / count_tune))
    influence.sort(key=lambda value: abs(value[1]), reverse=True)
    details = {
        "decision": decision,
        "seed": SEED,
        "draws": DRAWS,
        "screening": screening,
        "prior_tune": {"passed": prior_tune, "total": count_tune, "passed_gate": prior_passes},
        "prior_accept": {"passed": prior_accept, "total": count_accept},
        "prior_tune_detail": prior_detail,
        "prior_accept_detail": prior_accept_detail,
        "tune": {"passed": tuned, "total": count_tune},
        "accept": {"passed": accepted, "total": count_accept},
        "best_tune_rate": high,
        "standard_error": se,
        "platform_draws": len(platform_draws),
        "prior_in_platform": in_platform,
        "platform_fraction": len(platform_draws) / DRAWS,
        "adopted_version": prior.version,
        "parameters": {
            "/".join(axis): {"prior": value.value, "selected": final[axis]}
            for axis, value in dimensions.items()
        },
        "sensitivity": [
            {"axis": axis, "change_in_pass_rate": change} for axis, change in influence
        ],
        "regression": {
            "tune": _regression_report(tune, prior),
            "accept": _regression_report(accept, prior),
        },
    }
    return selected, platform, details


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-world", type=Path, required=True)
    parser.add_argument(
        "--validation", type=Path, nargs=3, metavar=("BASE", "FIRST", "GUARDED"), required=True
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    prior = load_parameters(PRIOR)
    groups = groups_for_snapshot(args.private_world)
    checks = build_checks(groups, prior)
    selected, platform, report = calibrate(checks, prior)
    source_path = args.private_world / "rakuten-v1.manifest.json"
    snapshot_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
    report["group_counts"] = {split: len(items) for split, items in groups.items()}
    report["templates"] = {
        split: sorted({check.template for check in checks if check.split == split})
        for split in groups
    }
    report["snapshot_manifest_sha256"] = snapshot_hash
    report["check_version"] = f"phase2-rakuten-taste-checks-v2-{snapshot_hash[:8]}"
    args.out.mkdir(parents=True, exist_ok=True)
    parameters_file = args.out / "parameters-rakuten-v2.json"
    if selected is not None:
        selected = selected.model_copy(
            update={
                "state": "frozen-rakuten-taste",
                "version": f"phase2-rakuten-calibration-v2-{snapshot_hash[:8]}",
            }
        )
        report["adopted_version"] = selected.version
        parameters_file.write_text(selected.model_dump_json(indent=2) + "\n", encoding="utf-8")
    else:
        if parameters_file.exists():
            raise ValueError("输出目录已有采用版参数，请使用新目录保存未验收的诊断")
        platform = [
            row.model_copy(update={"state": "diagnostic-prior-gate-failed"}) for row in platform
        ]
    report["replay"] = replay(args.validation, platform)
    (args.out / "taste-v2.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (args.out / "taste-v2-platform.jsonl").write_text(
        "".join(row.model_dump_json() + "\n" for row in platform), encoding="utf-8"
    )
    print(
        "先验关卡",
        report["prior_tune"],
        "平台抽样数",
        report["platform_draws"],
        "决定",
        report["decision"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
