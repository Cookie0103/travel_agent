"""模拟酒店报价与同口径比较的纯规则；金额和比较结论不由模型填写。"""

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_serializer, model_validator

from backend.domain.evidence import evidence_conditions
from backend.domain.hotel_details import StoredHotelDetails
from backend.domain.hotel_recovery import exceeds_cap
from backend.domain.travel_request import (
    LegacyRequestSnapshot,
    TravelRequest,
    budget_scope,
    legacy_request,
    same_city,
    trip_segments,
)

Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]


class HotelRate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    rate_id: str
    hotel_id: str
    hotel_name: str
    room_type: str
    city: str = "京都"
    currency: Literal["JPY"] = "JPY"
    max_guests_per_room: int = Field(strict=True, ge=1, le=6)
    base_per_room_night: Money
    tax_per_room_night: Money | None
    fee_per_room_night: Money | None
    weekend_surcharge: Money = Decimal(0)
    dated_base_per_room_night: dict[date, Money] = Field(default_factory=dict)
    breakfast: bool
    refundable: bool
    available_from: date
    available_until: date


PARTNER_LABEL = "合作酒店"


class QuoteFields(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_serialization_defaults_required=True
    )
    offer_id: UUID = Field(default_factory=uuid4)
    rate_id: str
    hotel_id: str
    hotel_name: str
    room_type: str
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    base_amount: Money
    tax_amount: Money | None
    fee_amount: Money | None
    breakfast: bool | None
    refundable: bool | None
    image_url: str | None = None
    review_average: float | None = None
    booking_url: str | None = None
    data_mode: Literal["fixture", "live", "synthetic"] = "fixture"
    included_total: Money | None = None
    total_reason: str | None = None
    quoted_at: AwareDatetime
    expires_at: AwareDatetime


class HotelOffer(QuoteFields):
    request: TravelRequest
    display_details: StoredHotelDetails | None = Field(default=None, exclude=True)

    @field_serializer("request")
    def legacy_snapshot(self, request: TravelRequest) -> LegacyRequestSnapshot:
        return LegacyRequestSnapshot.model_validate(legacy_request(request))

    @model_validator(mode="after")
    def valid_quote(self) -> Self:
        if self.request.hotel_requirements() or self.expires_at <= self.quoted_at:
            raise ValueError("报价必须具有完整入住条件和有效时间")
        return self

    def matches_evidence_conditions(self, conditions: Mapping[str, object]) -> bool:
        # ADR015：旧报价快照省略搜索地点，完整地点由外层证据与当前请求核对。
        expected = dict(conditions)
        if self.request.hotel_search_location is None:
            expected.pop("hotel_search_location", None)
        return evidence_conditions(self.request, "hotel_offer") == expected

    @property
    def partner(self) -> bool:
        return bool(self.display_details and self.display_details.partner)

    @property
    def total(self) -> Decimal | None:
        if self.data_mode in {"live", "synthetic"}:
            return self.included_total
        if self.tax_amount is None or self.fee_amount is None:
            return None
        return self.base_amount + self.tax_amount + self.fee_amount

    def budget_scope(self, request: TravelRequest) -> TravelRequest:
        scoped = request
        if request.segments:
            segment = next(
                (
                    segment
                    for segment in trip_segments(request)
                    if (segment.arrive, segment.depart)
                    == (self.request.start_date, self.request.end_date)
                    and same_city(segment.city, self.request.city or "")
                ),
                None,
            )
            scoped = (
                budget_scope(request, segment)
                if segment
                else request.model_copy(update={"lodging_budget": None})
            )
        return scoped

    def card(self, current: TravelRequest | None = None) -> dict[str, object]:
        total = self.total
        request = current or self.request
        scoped = self.budget_scope(request)
        return {
            **self.model_dump(mode="json", exclude={"request"}),
            **({"partner": True, "partner_label": PARTNER_LABEL} if self.partner else {}),
            "stay": evidence_conditions(self.request, "hotel_offer"),
            "request_revision": self.request.revision,
            "total": str(total) if total is not None else None,
            "lodging_exceeds_trip_budget": (
                total > request.budget if total is not None and request.budget is not None else None
            ),
            "lodging_exceeds_lodging_budget": exceeds_cap(self, scoped),
            **({"lodging_budget_unlimited": True} if scoped.lodging_budget_unlimited else {}),
            **(
                {
                    "nightly_room_prices": self.display_details.model_dump(mode="json")[
                        "nightly_room_prices"
                    ]
                }
                if self.display_details and self.display_details.nightly_room_prices is not None
                else {}
            ),
            "data_mode": self.data_mode,
        }


def quote(rate: HotelRate, request: TravelRequest, now: datetime) -> HotelOffer | None:
    if request.hotel_requirements():
        raise ValueError("入住条件不完整")
    assert request.start_date and request.end_date and request.rooms and request.adults
    nights = (request.end_date - request.start_date).days
    if (
        request.city != rate.city
        or request.currency != rate.currency
        or request.start_date < rate.available_from
        or request.end_date > rate.available_until
        or request.adults + len(request.child_ages or ()) > request.rooms * rate.max_guests_per_room
    ):
        return None
    # 按房晚计费，全部入住者都计入容量；不猜测婴儿免费或儿童优惠。
    dates = (request.start_date + timedelta(days=offset) for offset in range(nights))
    base_prices = tuple(
        rate.dated_base_per_room_night.get(
            day, rate.base_per_room_night + (rate.weekend_surcharge if day.weekday() >= 5 else 0)
        )
        for day in dates
    )
    units = nights * request.rooms
    return HotelOffer(
        **rate.model_dump(
            include={
                "rate_id",
                "hotel_id",
                "hotel_name",
                "room_type",
                "currency",
                "breakfast",
                "refundable",
            }
        ),
        request=request,
        display_details=StoredHotelDetails(
            nightly_room_prices=tuple(
                base + rate.tax_per_room_night + rate.fee_per_room_night
                if rate.tax_per_room_night is not None and rate.fee_per_room_night is not None
                else None
                for base in base_prices
            )
        ),
        base_amount=sum(base_prices, Decimal(0)) * request.rooms,
        tax_amount=rate.tax_per_room_night * units if rate.tax_per_room_night is not None else None,
        fee_amount=rate.fee_per_room_night * units if rate.fee_per_room_night is not None else None,
        quoted_at=now,
        expires_at=now + timedelta(minutes=5),
    )


def compare(offers: tuple[HotelOffer, ...], now: datetime) -> dict[str, object]:
    if now.utcoffset() is None or not offers:
        raise ValueError("比较需要报价和带时区的时间")
    first = offers[0]
    reasons: list[str] = []
    if any(
        evidence_conditions(offer.request, "hotel_offer")
        != evidence_conditions(first.request, "hotel_offer")
        for offer in offers
    ):
        reasons.append("入住日期、人数或房间数不同")
    if any(offer.currency != first.currency for offer in offers):
        reasons.append("币种不同")
    if any(offer.currency != offer.request.currency for offer in offers):
        reasons.append("报价币种与旅行条件不匹配")
    if any(offer.total is None for offer in offers):
        reasons.extend(
            dict.fromkeys(
                offer.total_reason or "税费缺失，无法比较含税费总价"
                for offer in offers
                if offer.total is None
            )
        )
    if any(not offer.quoted_at <= now < offer.expires_at for offer in offers):
        reasons.append("报价未生效或已过期")
    totals = [offer.total for offer in offers if offer.total is not None]
    minimum = min(totals) if not reasons else None
    return {
        "comparable": not reasons,
        "reasons": reasons,
        "lowest_offer_ids": [
            str(offer.offer_id)
            for offer in offers
            if minimum is not None and offer.total == minimum
        ],
        "scope": "仅比较列出的含税费住宿总价；早餐、退款分别展示；不代表全程预算满足",
    }
