"""核对用户指定的主景点和该项雨天选择。天气与备选可用性沿用业务校验。"""

from backend.domain.opening_hours import TOKYO
from backend.domain.place_names import place_name_key
from eval.v3.cases import WeatherPlanCheck
from eval.v3.facts import Snapshot


def weather_plan_matches(check: WeatherPlanCheck, snapshot: Snapshot) -> bool:
    draft = snapshot.draft
    if draft is None:
        return False
    target = place_name_key(check.place)
    found = False
    for index, item in enumerate(draft.content.items):
        if check.day and item.start.astimezone(TOKYO).date().isoformat() != check.day:
            continue
        place = snapshot.places.get(item.place_evidence_id)
        if not place or target not in {place_name_key(n) for n in (place.name, *place.aliases)}:
            continue
        found = True
        backup = item.rain_alternative_place_evidence_id
        if check.backup == "forbidden" and backup is not None:
            return False
        if check.backup == "required":
            if backup is None or backup not in snapshot.places:
                return False
            # 不得借用其他项目的备选或全局通过状态。
            if not any(
                row.subject == f"item:{index}"
                and row.code in {"rain_plan", "rain_plan_required"}
                and row.status == "verified"
                for row in draft.validation.checks
            ):
                return False
    return found
