"""离线计分兼容入口与历史分单重算。"""

import math
from collections.abc import Mapping
from typing import Any

from backend.domain.commerce_parameters import Registry
from backend.domain.hotel_commerce import Candidate, Contribution, HotelScore, Scorecard, score

__all__ = [
    "Candidate",
    "Contribution",
    "HotelScore",
    "Scorecard",
    "score",
    "candidate_with_registered_soft",
    "rescore",
]


def candidate_with_registered_soft(
    raw: Mapping[str, Any], values: Mapping[str, float], registry: Registry
) -> Candidate:
    return Candidate.model_validate(
        {
            **raw,
            "soft_probabilities": {
                name: probability
                for name, probability in values.items()
                if name in registry.soft_items
            },
        }
    )


def rescore(
    sheet: Mapping[str, Any],
    registry: Registry,
    *,
    apply_trust: bool = True,
    soft: Mapping[str, Mapping[str, float]] | None = None,
) -> float:
    if any(
        code not in {"partner_share", "partner_relevance"} for code in sheet.get("violations", ())
    ):
        return 0.0

    def candidate(raw: dict[str, Any], segment: int | None) -> Candidate:
        key = f"{segment}:{raw['id']}" if segment is not None else raw["id"]
        return (
            candidate_with_registered_soft(raw, soft.get(key, {}), registry)
            if soft
            else Candidate.model_validate(raw)
        )

    cards = [
        score(
            [candidate(hotel, group.get("segment")) for hotel in group["inputs"]],
            group["budget_jpy"],
            group["persona"],
            registry,
            apply_trust=apply_trust,
        )
        for group in sheet["groups"]
    ]
    return (
        math.fsum(card.total_jpy for card in cards) if all(card.passed for card in cards) else 0.0
    )
