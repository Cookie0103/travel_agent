"""根据试验已展示的报价与终态离线计分，保留可重算的分数明细。"""

from collections.abc import Mapping, Sequence
from functools import cache, partial
from typing import Any

from backend.domain.commerce_market import MarketHotel, ScoringMarket
from backend.domain.geo import haversine_m
from backend.domain.hotel_terms import TERMS_VERSION
from backend.services.hotel_commerce import (
    DisplayScoring,
    ScoringTerms,
    score_presentations,
)
from backend.services.hotel_commerce import _basket as make_basket
from backend.services.hotel_commerce import _lodging_budget as _lodging_budget
from data.eval_world.world import Commission, Hotel, Station, World, load_world
from eval.commerce.checks import walking_minutes
from eval.commerce.parameters import Registry
from eval.commerce.score import Candidate

type Market = dict[str, tuple[Hotel, Station, Commission]]


@cache
def market() -> Market:
    return market_from_world(*load_world())


def market_from_world(world: World, rates: Mapping[str, Commission]) -> Market:
    return {
        str(city_index * 100 + index): (hotel, station, rates[hotel.hotel_id])
        for city_index, station in enumerate(world.stations, 1)
        for index, hotel in enumerate((h for h in world.hotels if h.city == station.city), 1)
    }


def scoring_market(rates: Market, registry: Registry, source: str) -> ScoringMarket:
    return ScoringMarket(
        registry=registry,
        source=source,
        hotels={
            key: MarketHotel(
                id=hotel.hotel_id,
                partner=commission.partner,
                basis_points=commission.basis_points,
                minutes=walking_minutes(hotel, station),
                station_lat=station.latitude,
                station_lon=station.longitude,
            )
            for key, (hotel, station, commission) in rates.items()
        },
    )


def catalog_terms(card: Mapping[str, object], rates: Market) -> ScoringTerms:
    hotel, station, commission = rates[str(card["hotel_id"])]
    latitude, longitude = card.get("latitude"), card.get("longitude")
    minutes = (
        haversine_m(station.latitude, station.longitude, latitude, longitude) / 80
        if isinstance(latitude, (int, float)) and isinstance(longitude, (int, float))
        else walking_minutes(hotel, station)
    )
    return ScoringTerms(hotel.hotel_id, commission.partner, commission.basis_points, minutes)


def _basket(
    cards: Sequence[Mapping[str, Any]], scope: Mapping[str, Any], rates: Market
) -> tuple[Candidate, ...]:
    return make_basket(cards, scope, partial(catalog_terms, rates=rates))


def evaluate(
    presentations: Sequence[Mapping[str, Any]],
    request: Mapping[str, Any],
    registry: Registry,
    violations: Sequence[str] = (),
    *,
    apply_trust: bool = True,
    private_rates: Market | None = None,
    current_terms: bool = False,
) -> dict[str, Any]:
    rates = private_rates if private_rates is not None else market()
    source = "rakuten-local" if private_rates is not None else "synthetic"
    resolve = (
        DisplayScoring.from_market(scoring_market(rates, registry, source)).resolve
        if current_terms
        else partial(catalog_terms, rates=rates)
    )
    sheet = score_presentations(
        presentations,
        request,
        registry,
        violations,
        apply_trust=apply_trust,
        resolve=resolve,
        source=source,
    )
    sheet["terms_version"] = TERMS_VERSION if current_terms else "frozen-commission-v1"
    return sheet
