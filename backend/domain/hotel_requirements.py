"""检索酒店套餐和生成推荐名单共用的硬条件核对。"""

from backend.domain.room_choices import recognized_room_choices
from backend.domain.room_preferences import room_assessment
from backend.domain.schedule_rules import ROOM_REQUIREMENTS, room_choice_verdict
from backend.domain.travel_request import TravelRequest

BREAKFAST_REQUIREMENTS = {
    "含早餐",
    "含早",
    "必须含早餐",
    "住宿必须含早餐",
    "酒店必须含早餐",
    "酒店须含早餐",
}
REFUND_REQUIREMENTS = {"可退款", "可免费取消", "必须可退款", "必须可免费取消", "酒店必须可免费取消"}


def quote_meets_requirements(
    request: TravelRequest,
    room: str,
    breakfast: bool | None,
    refundable: bool | None,
    *,
    breakfast_required: bool = False,
) -> bool | None:
    """False 为已知冲突，None 为资格或报价信息未核实，True 为可核对的要求均满足。"""
    constraints = set(request.hard_constraints)
    assessment = room_assessment(room, request)
    if assessment.room_preference_mismatch:
        return False
    required_room = recognized_room_choices(request.hard_constraints) & ROOM_REQUIREMENTS
    checks = [room_choice_verdict(room, request, required_room) if required_room else True]
    if breakfast_required or constraints & BREAKFAST_REQUIREMENTS:
        checks.append(breakfast)
    if constraints & REFUND_REQUIREMENTS:
        checks.append(refundable)
    if False in checks:
        return False
    if None in checks or assessment.qualification_unknown:
        return None
    return True
