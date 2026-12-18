"""按所在地和日期核对降水与有证据的雨天备选。"""

import re
from collections.abc import Mapping
from datetime import date
from uuid import UUID

from pydantic import ValidationError

from backend.domain.catalog import SIGHTSEEING_CATEGORIES, Place, inferred_indoor
from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import CheckStatus, ItineraryProposal, ValidationCheck
from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from backend.domain.regional_rules import place_opening_state
from backend.domain.travel_request import city_key, same_city
from backend.domain.validation_levels import rule_status

type RainForecast = Mapping[tuple[str, date], int | None]

_RAIN_BACKUP = re.compile(
    r"(?:遇雨|雨天|下雨|降雨)(?:的时候|时|日)?[，,:]*(?:就|则)?"
    r"(?:一定要|必须|务必|要|需要|需|请)?"
    r"(?:准备|提供|安排|换成|改成|保留|预留|留|改去|能换|有|可换|可改)"
    r"(?:一个|一处|至少一个|可用的|就近的|同城的)?(?:室内|备选|替代)"
)


def is_rain_requirement(text: str) -> bool:
    normalized = place_name_key(text)
    label, _, value = normalized.partition(":")
    if label in {"雨天备选", "下雨备选", "雨天室内备选"}:
        return not value.startswith(("不", "无需", "无要求", "取消", "可选"))
    return _RAIN_BACKUP.search(normalized) is not None


def rain_checks(
    proposal: ItineraryProposal,
    places: list[Place | None],
    evidence: dict[UUID, EvidenceRecord],
    forecast: RainForecast,
    threshold: int,
    *,
    required: bool = False,
) -> list[ValidationCheck]:
    code = "rain_plan_required" if required else "rain_plan"
    by_city = {(city_key(city), day): probability for (city, day), probability in forecast.items()}
    checks: list[ValidationCheck] = []
    unknown_days: set[tuple[str, date]] = set()
    # 每个替代方案都应能与原行程和其他已选备选同时成立。检索编号更新不改变场馆身份。
    used = {p.place_id for p in places if p is not None}
    for index, (item, place) in enumerate(zip(proposal.items, places, strict=True)):
        if place is None or place.category.strip().casefold() not in SIGHTSEEING_CATEGORIES:
            continue
        indoor = place.indoor if place.indoor is not None else inferred_indoor(place.category)
        if indoor is True:
            continue
        key = (city_key(place.city), item.start.astimezone(TOKYO).date())
        probability = by_city.get(key)
        if probability is None and key in unknown_days:
            continue
        status: CheckStatus
        if probability is None:
            unknown_days.add(key)
            status, message = "unknown", f"{place.city} {key[1]} 的降水概率未核实。"
        elif probability < threshold:
            continue
        elif indoor is None:
            status, message = "unknown", "该景点的室内外属性未核实，建议准备室内项目。"
        else:
            alternative = (
                evidence.get(item.rain_alternative_place_evidence_id)
                if item.rain_alternative_place_evidence_id
                else None
            )
            backup = None
            if alternative and alternative.kind == "place" and alternative.status == "verified":
                try:
                    backup = Place.model_validate(alternative.value)
                except ValidationError:
                    # 只有地点 ID 的记录无法证明同城、室内或营业时间。
                    backup = None
            valid = (
                backup is not None
                and alternative is not None
                and backup.place_id == alternative.entity_id
                and backup.category.strip().casefold() in SIGHTSEEING_CATEGORIES
                and same_city(backup.city, place.city)
                and (
                    backup.indoor if backup.indoor is not None else inferred_indoor(backup.category)
                )
                is True
                and item.end > item.start
                and place_opening_state(backup, item.start, item.end) == "open"
            )
            if not valid or backup is None:
                status = rule_status(code, False)
                message = f"降水概率 {probability}%，请换室内项目或提供同城且该时段营业的室内景点。"
            elif backup.place_id in used:
                status = rule_status(code, False)
                message = (
                    "切换后与已安排景点或其他雨天备选重复，请保留原活动，"
                    "另选尚未使用的同城室内景点，重新核实营业时间和相邻路线。"
                )
            else:
                used.add(backup.place_id)
                status = "verified"
                message = (
                    f"降水概率 {probability}%，室内备选为「{backup.name}」，该时段营业。"
                    "实际切换前仍须核对相邻路线。"
                )
        checks.append(
            ValidationCheck(
                subject=f"item:{index}",
                status=status,
                code="rain_plan_required" if required else "rain_plan",
                message=message,
            )
        )
    return checks
