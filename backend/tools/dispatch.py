"""跨轮交接。权限来自当前服务端状态，不能从历史叙述或模型参数推断。"""

import re

from pydantic import BaseModel, ConfigDict, Field

from backend.domain.visit_clause import ClauseProgram
from backend.tools.hotel_followup import Program
from backend.tools.party_clause import PartyProgram


class Dispatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    clause: ClauseProgram
    display: Program
    party: PartyProgram | None = Field(default=None, exclude_if=lambda value: value is None)


PENDING = (
    "出行表单仍在等待提交。没有生成新的表单，请用户回到之前的出行表单完成确认。"
    "只提醒一次，不要声称本轮发出了新表单，不要继续搜索或规划。"
)
RECEIPT = (
    "本轮只确认用户刚刚选定的住宿。简短告知已记录选择、尚未预订或付款。"
    "不要生成行程或假设用户同意后续操作。"
)
_PICK = re.compile(
    r"(?:我|我们)?(?:就|已经|已)?(?:选|选了|选好|选好了|确认|确定|要|定)(?:了)?"
    r"(?:这家|这个|这几家|这些|各段|上述)?(?:酒店|住宿|旅馆|民宿)?(?:吧|了)?[！!。]?"
)


def receipt_only(state: dict[str, object], choice_text: str) -> bool:
    """只有本轮验过的选店手势、明确只要酒店且无后续待办，才可以结束。"""
    dialogue = state.get("conversation")
    if (
        not choice_text
        or not _PICK.fullmatch("".join(choice_text.split()))
        or not state.get("selected_hotel_stays")
        or any(
            state.get(k)
            for k in (
                "awaiting_travel_details",
                "pending_draft",
                "saved_plan",
                "remaining_hotel_segments",
                "requires_hotel_selection",
                "bookings",
                "bookings_truncated",
                "lodging_skipped",
            )
        )
        or not isinstance(dialogue, dict)
        or dialogue.get("pending_tasks") != []
        or dialogue.get("ready_tasks") != []
        or dialogue.get("awaiting_field")
        or dialogue.get("goal_prompt_truncated") is not False
    ):
        return False
    goal = dialogue.get("goal_prompt")
    return goal is None or (
        isinstance(goal, str)
        and bool(re.search("住宿|酒店|旅馆|民宿", goal))
        and not re.search("行程|规划|安排|景点|路线|怎么玩|攻略|交通|餐厅", goal)
    )
