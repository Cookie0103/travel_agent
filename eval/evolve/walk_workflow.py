"""仅供离线实验。由未完成的换点轨迹选择核对项，执行时仅绑定本次草稿的字段。"""

from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from backend.domain.catalog import Place
from backend.domain.draft_edits import EditGoal, _slots
from backend.domain.plans import PlanContent
from backend.domain.travel_request import TravelRequest

# 只能启用审核过的核对项，不能从模型文本或供应商返回中写入提示。
_SECTIONS = {
    "wrong_place_slot": "place_binding",
    "unexpected_note_change": "note",
    "repeated_stale_revision": "revision",
    "patch_item_locked": "target",
    "draft_edit_goal:ambiguous": "clarify",
    "draft_edit_conflict:route_scope": "route",
    "draft_edit_conflict:route_gap": "gap",
    "draft_edit_goal:time": "time",
}


@dataclass(frozen=True)
class FailedEdit:
    completed: bool
    tags: tuple[str, ...]


def learn(rows: Iterable[FailedEdit]) -> frozenset[str]:
    """只产生候选。一次失败即可提出核对项，能否保留要看后续配对实测。"""
    return frozenset(
        _SECTIONS[tag]
        for row in rows
        if row.completed is False
        for tag in row.tags
        if tag in _SECTIONS
    )


def prepare(
    rules: frozenset[str],
    goal: EditGoal | None,
    content: PlanContent,
    request: TravelRequest,
    places: dict[UUID, Place],
) -> dict[str, object]:
    """与终态验收共用项目定位，绝不把锁定或多义项直接交给模型选。"""
    if (
        not rules
        or not goal
        or goal.meal
        or goal.remove
        or goal.cafe
        or request.transport != "walk"
    ):
        return {}
    slots = _slots(goal, request, content.proposal(request.revision), places)
    if slots is None:
        return {}
    if len(slots) != 1:
        if "clarify" in rules:
            return {"clarify": "原景点不唯一，先请用户明确原稿哪一项。不要猜、查路线或暂存。"}
        return {}
    i = slots[0]
    if i == 0 or i + 1 >= len(content.items):
        return {}
    left, target, right = content.items[i - 1 : i + 2]
    if (
        target.locked
        or not (left.locked and right.locked)
        or len({item.start.date() for item in (left, target, right)}) != 1
    ):
        return {}
    gaps = [
        int((end - start).total_seconds() // 60)
        for start, end in ((left.end, target.start), (target.end, right.start))
    ]
    if min(gaps) <= 0:
        return {}
    hints: dict[str, object] = {}
    if "target" in rules:
        hints["target_item_id"] = str(target.item_id)
        hints["operation"] = "仅更新此景点。前后锁定项是路线端点，不能作为替换对象。"
    if "time" in rules:
        hints["keep_start_end"] = [target.start.isoformat(), target.end.isoformat()]
    if "route" in rules:
        hints["route_binding"] = (
            "用同一个候选的place证据与前后站批量查两段。前站到候选的路线证据填"
            "operation.item.route_evidence_id，候选到后站的填change.next_route_evidence_id。"
        )
    if "gap" in rules:
        hints["minutes"] = gaps
        hints["check"] = (
            "按用户许可顺序核查，用户无偏好时先试列表首项。两段实查用时各不超过对应空档才暂存。"
            "任一超时就核查另一个获准候选，不得挪动或缩短原时段。暂存成功再展示新稿。"
        )
    if "note" in rules:
        hints["note"] = "保持原项目备注不变，原值为空时不要填 note。"
    if "revision" in rules:
        hints["revision"] = (
            "仅换景点时不要改旅行条件。若用户同时要求改变条件，须先处理条件变化，"
            "旧稿已不适用时停下并说明，不能重试旧版本。"
        )
    return hints


def diagnose(
    *, completed: bool, changed_fields: frozenset[str], stale_after_update: int
) -> FailedEdit:
    """从只许换点的差量审计与工具拒绝次数提取证据，不读取备注内容。"""
    tags: list[str] = []
    if not completed:
        if "note" in changed_fields:
            tags.append("unexpected_note_change")
        if stale_after_update >= 2:
            tags.append("repeated_stale_revision")
    return FailedEdit(completed, tuple(tags))
