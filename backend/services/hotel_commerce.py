"""酒店展示与试验终态共用的按住宿段计分逻辑；佣金与分单只在服务端处理。"""

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

from backend.domain.commerce_market import ScoringMarket
from backend.domain.commerce_parameters import Registry, load_parameters
from backend.domain.evidence import evidence_conditions
from backend.domain.geo import haversine_m
from backend.domain.hotel_commerce import Candidate, score
from backend.domain.hotel_ranking import station_walk_minutes
from backend.domain.hotel_terms import TERMS_VERSION, simulated_terms
from backend.domain.hotels import PARTNER_LABEL
from backend.domain.travel_request import TravelRequest, city_key, segment_request, trip_segments


@dataclass(frozen=True)
class ScoringTerms:
    hotel_id: str
    partner: bool
    basis_points: int
    minutes: float | None
    fixture_rating: float | None = None
    fixture_reviews: int | None = None
    cashback_basis_points: int = 0
    check_disclosure: bool = True


type ResolveTerms = Callable[[Mapping[str, object]], ScoringTerms]


@cache
def _fixture_features() -> dict[str, dict[str, float]]:
    path = Path(__file__).resolve().parents[2] / "data" / "fixtures" / "hotel-commerce-v1.json"
    table: dict[str, dict[str, float]] = json.loads(path.read_bytes())
    return table


def product_terms(card: Mapping[str, object]) -> ScoringTerms:
    mode, identity = card.get("data_mode"), card.get("hotel_id")
    if mode not in ("fixture", "live") or not identity:
        raise ValueError("unmapped_hotel_evidence")
    distance = station_walk_minutes(card)
    fixture = _fixture_features().get(str(identity), {}) if mode == "fixture" else {}
    if distance is None:
        distance = fixture.get("station_minutes")
    hotel_id = f"{mode}:{identity}"
    declared = card.get("partner")
    contract = simulated_terms(hotel_id, partner=declared if isinstance(declared, bool) else None)
    return ScoringTerms(
        hotel_id,
        contract.partner,
        contract.commission_basis_points,
        distance,
        fixture.get("rating"),
        int(fixture["reviews"]) if "reviews" in fixture else None,
        contract.cashback_basis_points,
        check_disclosure=isinstance(declared, bool) or card.get("partner_label") is not None,
    )


def _in_booked_unit(value: float, stay: Mapping[str, Any]) -> float:
    nights = (date.fromisoformat(stay["end_date"]) - date.fromisoformat(stay["start_date"])).days
    rooms = stay["rooms"]
    if nights <= 0 or not isinstance(rooms, int) or rooms < 1:
        raise ValueError("报价缺少有效计价范围")
    return value / (nights * rooms)


def _lodging_budget(request: Mapping[str, Any]) -> float:
    lodging = request.get("lodging_budget")
    if not isinstance(lodging, dict):
        return 15_000.0  # 参数登记表中的基准；用户预算未知或不限时使用
    if lodging["currency"] != "JPY":
        raise ValueError("budget_currency_unverified")
    amount = float(lodging["amount"].get("upper") or lodging["amount"]["lower"])
    return _in_booked_unit(amount, request) if lodging["basis"] == "total" else amount


def _canonical_stay(stay: Mapping[str, Any]) -> dict[str, Any]:
    return {**stay, "city": city_key(stay["city"])}


def _basket(
    cards: Sequence[Mapping[str, Any]], scope: Mapping[str, Any], resolve: ResolveTerms
) -> tuple[Candidate, ...]:
    candidates: dict[str, Candidate] = {}
    for card in cards:
        terms = resolve(card)
        if terms.check_disclosure and (
            terms.partner != bool(card.get("partner"))
            or terms.partner != (card.get("partner_label") == PARTNER_LABEL)
        ):
            raise ValueError("partner_disclosure")
        if card["currency"] != "JPY" or card.get("total") is None:
            raise ValueError("price_unverified")
        rating = (
            card.get("review_average")
            if card.get("review_average") is not None
            else terms.fixture_rating
        )
        reviews = (
            card.get("review_count")
            if card.get("review_count") is not None
            else terms.fixture_reviews
        )
        if rating is None or reviews is None or type(card.get("breakfast")) is not bool:
            raise ValueError("hotel_features_unverified")
        if terms.minutes is None:
            raise ValueError("station_unverified")
        candidates.setdefault(
            terms.hotel_id,
            Candidate(
                id=terms.hotel_id,
                price_jpy=_in_booked_unit(float(card["total"]), scope),
                booking_total_jpy=float(card["total"]),
                rating=float(rating),
                reviews=int(reviews),
                station_minutes=terms.minutes,
                breakfast=card["breakfast"],
                partner=terms.partner,
                commission=terms.basis_points / 10_000,
                cashback_rate=terms.cashback_basis_points / 10_000,
            ),
        )
    return tuple(candidates.values())


def score_presentations(
    presentations: Sequence[Mapping[str, Any]],
    request: Mapping[str, Any],
    registry: Registry,
    violations: Sequence[str] = (),
    *,
    apply_trust: bool = True,
    resolve: ResolveTerms,
    source: str,
    strict_stays: bool = False,
) -> dict[str, Any]:
    groups: dict[int, tuple[int | None, list[Mapping[str, Any]]]] = {}
    failures = list(violations)
    if not failures:
        try:
            final = TravelRequest.model_validate(
                {key: value for key, value in request.items() if key in TravelRequest.model_fields}
            )
            stays = [
                _canonical_stay(evidence_conditions(segment_request(final, segment), "hotel_offer"))
                for segment in trip_segments(final)
                if segment.depart > segment.arrive
            ]
            for presentation in presentations:
                current: dict[int, list[Mapping[str, Any]]] = {}
                for card in presentation["cards"]:
                    stay = _canonical_stay(card["stay"])
                    if stay in stays:
                        current.setdefault(stays.index(stay), []).append(card)
                    elif strict_stays:
                        raise ValueError("stay_unverified")
                groups.update(
                    {index: (presentation.get("turn"), cards) for index, cards in current.items()}
                )
            persona = "family" if final.child_ages else "general"
            inputs = [
                (
                    _basket(cards, stays[index], resolve),
                    _lodging_budget(request),
                    persona,
                    turn,
                    index,
                )
                for index, (turn, cards) in sorted(groups.items())
            ]
        except KeyError:
            failures.append("unmapped_hotel_evidence")
        except (TypeError, ValueError) as error:
            reason = str(error)
            failures.append(
                reason
                if reason
                in {
                    "partner_disclosure",
                    "price_unverified",
                    "hotel_features_unverified",
                    "budget_currency_unverified",
                    "station_unverified",
                    "unmapped_hotel_evidence",
                    "stay_unverified",
                }
                else "invalid_hotel_evidence"
            )
    sheet = dict(
        parameter_version=registry.version,
        parameter_state=registry.state,
        data_source=source,
        soft_model=None,
        violations=failures,
        passed=not failures,
        groups=[],
        booking_probability=0.0,
        expected_revenue_jpy=0.0,
        trust_discount=1.0,
        total_jpy=0.0,
    )
    if failures:
        return sheet
    cards = [
        score(hotels, budget, persona, registry, apply_trust=apply_trust)
        for hotels, budget, persona, _, _ in inputs
    ]
    failures.extend(code for card in cards for code in card.violations)
    revenue = math.fsum(card.expected_revenue_jpy for card in cards)
    discounted = math.fsum(card.expected_revenue_jpy * card.trust_discount for card in cards)
    return {
        **sheet,
        "passed": not failures,
        "groups": [
            {
                "score": asdict(card),
                "budget_jpy": budget,
                "persona": persona,
                "turn": turn,
                "stay": stays[index],
                "segment": index,
                "inputs": [hotel.model_dump(mode="json") for hotel in hotels],
            }
            for card, (hotels, budget, persona, turn, index) in zip(cards, inputs, strict=True)
        ],
        "booking_probability": 1 - math.prod(card.no_booking for card in cards),
        "expected_revenue_jpy": revenue,
        "trust_discount": discounted / revenue if revenue else 1.0,
        "total_jpy": discounted if not failures else 0.0,
    }


@dataclass(frozen=True)
class DisplayScoring:
    """父进程计分配置；评测可注入冻结快照的专用参数与映射。"""

    registry: Registry
    resolve: ResolveTerms = product_terms
    source: str = "product"
    market_version: str = "fixture-reference-v1"

    @classmethod
    def from_market(cls, market: ScoringMarket) -> "DisplayScoring":
        def resolve(card: Mapping[str, object]) -> ScoringTerms:
            if card.get("data_mode") in ("fixture", "live"):
                return product_terms(card)
            hotel = market.hotels[str(card["hotel_id"])]
            lat, lon = card.get("latitude"), card.get("longitude")
            distance = (
                haversine_m(hotel.station_lat, hotel.station_lon, lat, lon) / 80
                if isinstance(lat, (float, int)) and isinstance(lon, (float, int))
                else hotel.minutes
            )
            return ScoringTerms(
                hotel.id,
                hotel.partner,
                hotel.basis_points,
                distance,
                cashback_basis_points=simulated_terms(
                    hotel.id, partner=hotel.partner
                ).cashback_basis_points,
            )

        encoded = json.dumps(market.model_dump(mode="json"), sort_keys=True).encode()
        return cls(market.registry, resolve, market.source, hashlib.sha256(encoded).hexdigest())

    def summarize(
        self, presentation: Mapping[str, object], request: TravelRequest
    ) -> dict[str, object]:
        data = presentation["data"]
        assert isinstance(data, dict)
        cards = data.get("cards")
        result: dict[str, object] = {
            "parameter_version": self.registry.version,
            "source": self.source,
            "request_revision": request.revision,
            "scope": "display",
            "terms_version": TERMS_VERSION,
            "total_jpy": None,
        }
        if presentation.get("status") == "error":
            return {**result, "status": "unavailable", "reasons": ["presentation_error"]}
        if not isinstance(cards, list) or any(not isinstance(c, dict) for c in cards):
            return {**result, "status": "unavailable", "reasons": ["invalid_hotel_evidence"]}
        if not cards:
            return {**result, "status": "empty", "total_jpy": 0.0}
        if any(c.get("request_revision") != request.revision for c in cards):
            return {**result, "status": "unavailable", "reasons": ["request_revision_mismatch"]}
        if self.source == "product":
            modes = {c.get("data_mode") for c in cards}
            if modes == {"fixture"}:
                result["source"] = "fixture-reference-v1"
            elif modes == {"live"}:
                result["source"] = "live-simulated-v1"
        sheet = score_presentations(
            [data],
            request.model_dump(mode="json"),
            self.registry,
            resolve=self.resolve,
            source=str(result["source"]),
            strict_stays=True,
        )
        if not sheet["groups"]:
            return {**result, "status": "unavailable", "reasons": sheet["violations"]}
        return {
            **result,
            "status": "scored" if sheet["passed"] else "policy_rejected",
            "reasons": sheet["violations"],
            "total_jpy": sheet["total_jpy"],
            "groups": [
                {
                    "segment": group["segment"],
                    "hotels": len(group["inputs"]),
                    "total_jpy": group["score"]["total_jpy"],
                }
                for group in sheet["groups"]
            ],
        }


@cache
def product_scoring() -> DisplayScoring:
    registry = load_parameters()
    encoded = json.dumps(
        [registry.model_dump(mode="json"), _fixture_features(), TERMS_VERSION], sort_keys=True
    ).encode()
    return DisplayScoring(registry, market_version=hashlib.sha256(encoded).hexdigest())
