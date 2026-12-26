"""有序条件只能选择一次补丁变换。原服务仍负责授权、修订号、合并与提交。"""

import re
import unicodedata
from datetime import date
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from backend.domain.commitments import names, register, stated_visits
from backend.domain.schedule_rules import required_places
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest

type Condition = Literal["named", "deferred", "pace", "delete", "keep", "echo"]
type Action = Literal["register", "isolate", "retain", "withdraw", "stop"]
type Rule = tuple[Condition, Action]

# 只隔离独立的节奏否定句。不能删除“如果有空”等限制语，余句仍走原登记器。
_PACE = re.compile(r"(?:(?:我|我们|全程)?不想(?:太|这么|那么)?赶|不想走太多路)")
_DEFER = re.compile(
    r"等我(?:确认|决定)(?:后)?(?:再)?(?:加|记|登记|安排|排)|等确定|再登记|别加|举例"
    r"|只是示例|仅供参考|只想了解|只作参考|印象中"
)
_KEEP = re.compile(
    r"(?:我)?(?:只|仅)(?:换|改|调整|更换)(?:酒店|住宿|房型)[,。](?:其他|景点|行程)不变"
)


class VisitProgram(BaseModel):
    """第一条匹配的分支获选。无匹配、证据不充分、版本不一致都不改原动作。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    rules: tuple[Rule, ...] = Field(default=(), max_length=6)
    rank: StrictBool = False

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({tag for tag, _ in self.rules}) != len(self.rules):
            raise ValueError("同一条件只能出现一次")
        return self

    def choose(self, tags: tuple[Condition, ...]) -> Action:
        return next((action for key, action in self.rules if key in tags), "stop")


def _isolate(text: str) -> str:
    clauses = re.split(r"[,。;]", text)
    if len(clauses) == 2:
        for i in range(2):
            if _PACE.fullmatch(clauses[i]) and stated_visits(clauses[1 - i]):
                return clauses[1 - i]
    return ""


def signals(
    patch: ConversationRequestPatch, text: str, current: TravelRequest
) -> tuple[tuple[Condition, ...], str]:
    """只用本轮可信原话、已有状态与模型补丁，不会读题目、期望或未来结果。"""
    if patch.expected_revision != current.revision or "hard_constraints" in patch.clear:
        return (), ""
    compact = "".join(unicodedata.normalize("NFKC", text).split()).rstrip("。!")
    if not patch.remove_hard_constraints:
        tags: list[Condition] = []
        if _DEFER.search(compact):
            tags.append("deferred")
        if stated_visits(text):
            tags.append("named")
        elif isolated := _isolate(compact):
            return (*tags, "pace"), isolated
        return tuple(tags), text

    # 不代用户发起删除。收窄既有删除只针对一个已知条目，不碰复合承诺。
    if len(patch.remove_hard_constraints) != 1 or "hard_constraints" not in patch.explicit_fields:
        return (), ""
    (label,) = patch.remove_hard_constraints
    places = required_places(label)
    if len(places) != 1 or label not in current.hard_constraints:
        return (), ""
    if _KEEP.fullmatch(compact):
        return ("delete", "keep"), ""
    (place,) = places
    incoming = patch.set_fields.hard_constraints
    kept = tuple(item for item in incoming if item != label)
    if (
        compact in {f"取消{place}", f"{place}不去了", f"不去{place}了", f"撤回{place}的必去要求"}
        and label in incoming
        and not set(kept) - set(current.hard_constraints)
        and not names(kept) & names((label,))
    ):
        return ("delete", "echo"), ""
    return ("delete",), ""


def recover(
    patch: ConversationRequestPatch,
    text: str,
    current: TravelRequest,
    today: date,
    program: VisitProgram,
) -> tuple[ConversationRequestPatch, tuple[str, ...]]:
    tags, isolated = signals(patch, text, current)
    action = program.choose(tags)
    if action == "register" and "named" in tags:
        return register(patch, text, current, today)
    if action == "isolate" and "pace" in tags and "deferred" not in tags:
        return register(patch, isolated, current, today)
    if action == "retain" and "keep" in tags:
        return patch.model_copy(update={"remove_hard_constraints": ()}), ()
    if action == "withdraw" and "echo" in tags:
        # 模型删除了一项，又在 set 中回传了它。只取消该项的重复写回。
        values = tuple(
            v for v in patch.set_fields.hard_constraints if v not in patch.remove_hard_constraints
        )
        fields = patch.set_fields.model_copy(update={"hard_constraints": values})
        return patch.model_copy(update={"set_fields": fields}), ()
    return patch, ()
