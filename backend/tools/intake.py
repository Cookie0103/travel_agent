"""首次报价前，试算原更新与一次完整补写。拒绝条件歧义，不做新的模型调用。"""

import hashlib
import re
from datetime import date

from pydantic import BaseModel, ConfigDict, StrictBool

from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelConditions,
    TravelRequest,
    apply_request_patch,
    same_city,
)
from backend.tools.grounding import _compact, _integer
from backend.tools.party_clause import _CITY, _NONE
from backend.tools.party_recovery import omitted_party


class Intake(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    whole: StrictBool = False
    child: StrictBool = False
    stay: StrictBool = False
    rooms: StrictBool = False

    def version(self) -> str:
        return hashlib.sha256(("intake-v1:" + self.model_dump_json()).encode()).hexdigest()


# 用整条受信输入匹配。同一类别多次出现时交还模型处理。
_DATES = re.compile(r"(?:日期是?)?(\d{1,2})(月|/)(\d{1,2})[日号]?(?:到|至|~)(\d{1,2})[日号]?(?!\d)")
_ROOMS = re.compile(r"([1-6一二两三四五六])间房")
_ADULTS = re.compile(r"(?:我们|我)?([1-9一二两三四五六七八九])(?:名|位|个)?(?:人|成人|大人)")
_DEST = re.compile(
    rf"(?:去|想去|来|帮我排个)?({_CITY})(?:([1-9一二两三四五六七八九])(?:天|日游|晚))?"
)
_OTHER = re.compile(
    r"(?:节奏(?:慢|快|标准)(?:一点|就行)?|(?:坐|搭|以)?(?:电车|地铁|公共交通|公交)(?:为主|就行)?|帮我(?:排|弄)个行程)"
)
_PARTY = re.compile(rf"{_NONE}|带着?(?:一个|一位)?\d{{1,2}}岁的?(?:孩子|小孩|儿童)")
_SEP = re.compile(r"[,。!;:、]+")


def evidence(
    text: str, today: date, actor: TravelRequest, *, known_adults: bool = False
) -> dict[str, object]:
    """只识别单个本年绝对区间；人数仅做交叉验证，不能用于推断无儿童。"""
    if re.search(r"\d\s+\d", text):
        return {}
    rest = _compact(text)
    if not rest or len(rest) > 180 or not actor.city or not actor.adults:
        return {}
    facts: dict[str, object] = {}
    seen: set[str] = set()
    nights: int | None = None
    duration: int | None = None
    total_headcount = False
    while rest:
        sep = _SEP.match(rest)
        if sep:
            rest = rest[sep.end() :]
            continue
        for kind, pattern in (
            ("city", _DEST),
            ("dates", _DATES),
            ("rooms", _ROOMS),
            ("adults", _ADULTS),
            ("party", _PARTY),
            ("other", _OTHER),
        ):
            match = pattern.match(rest)
            if match:
                key = kind
                break
        else:
            return {}
        if not match or (key in seen and key != "other"):
            return {}
        seen.add(key)
        if key == "city":
            if not same_city(actor.city, match[1]):
                return {}
            if match[2]:
                count = _integer(match[2])
                if count is None:
                    return {}
                nights = count if match[0].endswith("晚") else count - 1
        elif key == "dates":
            try:
                start = date(today.year, int(match[1]), int(match[3]))
                end = date(today.year, int(match[1]), int(match[4]))
            except ValueError:
                return {}
            if not today <= start < end:
                return {}
            duration = (end - start).days
            facts.update(start_date=start, end_date=end)
        elif key == "adults":
            if _integer(match[1]) != actor.adults:
                return {}
            total_headcount = not match[0].endswith(("成人", "大人"))
        elif key == "rooms":
            facts["rooms"] = _integer(match[1])
        elif key == "party":
            found = omitted_party(match[0], ("no_children", "age_in_trip"))
            if not found:
                return {}
            facts["child_ages"] = found[1]
        rest = rest[match.end() :]
    if "city" not in seen or "dates" not in seen:
        return {}
    if "adults" not in seen and not known_adults:
        return {}
    if total_headcount and (facts.get("child_ages") or actor.child_ages):
        return {}
    if nights is not None and duration != nights:
        return {}
    if any(getattr(actor, k) not in (None, v) for k, v in facts.items()):
        return {}
    return facts


def recover(
    patch: ConversationRequestPatch, text: str, current: TravelRequest, today: date, policy: Intake
) -> tuple[ConversationRequestPatch, tuple[str, ...]]:
    unchanged: tuple[ConversationRequestPatch, tuple[str, ...]] = (patch, ())
    if (
        current.revision != patch.expected_revision
        or patch.clear
        or patch.remove_hard_constraints
        or current.segments
        or patch.set_fields.segments
        or current.lodging_skipped
    ):
        return unchanged
    try:
        actor, changed = apply_request_patch(current, patch, today)
        touched = changed.intersection(
            {"city", "adults", "rooms", "start_date", "end_date", "child_ages"}
        )
        if not touched or any(getattr(current, k) is not None for k in touched):
            return unchanged
        facts = evidence(text, today, actor, known_adults=current.adults is not None)
        allow = {
            "child_ages": policy.child,
            "rooms": policy.rooms,
            "start_date": policy.stay,
            "end_date": policy.stay,
        }
        delta = {
            k: v
            for k, v in facts.items()
            if allow[k] and getattr(current, k) is None and getattr(actor, k) is None
        }
        if not delta or (policy.whole and set(delta) != set(actor.hotel_requirements())):
            return unchanged
        if not policy.whole and len(delta) > 1:
            # 单字段方案优先修复同行，日期不可拆成不一致的一对。
            first = next(k for k in allow if k in delta)
            delta = {
                k: v
                for k, v in delta.items()
                if k == first or first.endswith("_date") and k.endswith("_date")
            }
        fields = TravelConditions.model_validate(
            {**patch.set_fields.model_dump(exclude_unset=True), **delta}
        )
        trial = patch.model_copy(update={"set_fields": fields})
        alt, altered = apply_request_patch(current, trial, today)
    except ValueError:
        return unchanged
    if (
        altered != changed | set(delta)
        or alt != actor.model_copy(update=delta)
        or set(alt.hotel_requirements()) != set(actor.hotel_requirements()) - set(delta)
    ):
        return unchanged
    return trial, tuple(sorted(delta))
