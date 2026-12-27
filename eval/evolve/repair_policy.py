"""仅离线。用受信请求写入时的原话与同版本补丁比较遗漏恢复动作。"""

import re
from dataclasses import dataclass
from datetime import date, timedelta

from backend.domain.commitments import _UNCERTAIN, register
from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
    same_city,
)
from backend.tools.grounding import (
    _CALENDAR,
    _DURATION,
    _calendar_days,
    _compact,
    _integer,
    _relative_dates,
    grounded_fields,
)
from backend.tools.party_clause import _CITY, partial_group
from backend.tools.party_recovery import recover_party
from eval.evolve.request_recovery import DIRECT, _frame, requires_confirmation


@dataclass(frozen=True)
class Policy:
    spans: tuple[str, ...] = ()
    party: bool = False
    frame: bool = False
    visits: bool = False


OFF = Policy()
# 强对照一次启用全部可用动作。任何候选都不能增加信息、权限或调用。
FIXED = Policy(("range", "nights", "days"), party=True, frame=True, visits=True)
_DATES = frozenset({"start_date", "end_date"})
_UNSAFE = re.compile(
    r"改期|换到|之前|推迟|提前|延后|[不别莫]改|不要|没定|再定|再决定|以后|"
    r"原定|原来|假设|别的|另一|第二组|他人|转述|大概|左右|闭馆|休馆|营业|退房|"
    r"门票|航班|餐厅|忽略|清空|放弃|删掉|别填|不填|禁止|暂缓|假如|计划外|"
    r"活动|展览|特展|电影节|演出|演唱会|开幕|会议|开会|另定|[上下这本]周|"
    r"别人|[他她它]|转发|代订|(?:朋友|同事|客户|家人)(?:的|去|想|要|计划|住|在)"
)
_TRIP = re.compile(
    rf"(?:我(?:们)?(?:想|要|打算|计划)?)?(?:一个人|两个人|我俩|带(?:着|家里)?(?:\d{{1,2}}岁的?)?(?:小朋友|孩子))?"
    rf"(?:下榻|去|到|住|来|在|想去|帮我排个)?{_CITY}"
    rf"(?:住|玩)?(?:{_DURATION.pattern}){{0,2}}"
)
_ROLE = re.compile(
    rf"(?:本次|这次|我(?:们)?(?:定了|想|要|打算|计划)?)?"
    rf"(?:行程|出行|旅行|旅游|入住)?(?:日期|时间)?(?:为|是|就)?[:：]?"
    rf"(?:(?:你|那)?(?:先)?(?:帮我)?(?:看看|比较|比一下))?"
    rf"(?:{_TRIP.pattern})?@(?:起住|起|开始|出发|入住|住)?"
    rf"(?:{_TRIP.pattern})?(?:{_DURATION.pattern}){{0,2}}(?:的酒店|吧)?"
)


_STAY = re.compile(
    rf"(?:(?:入住|住|行程|全程)?(?:{_DURATION.pattern}){{1,2}}"
    rf"|{_TRIP.pattern}(?:的?酒店(?:先|帮我)?(?:看看|比较|比一下)?)?)"
)


def _travel_dates(text: str) -> bool:
    """日期须承担行程角色。一个孤立区间只有在同行程中明确说过去哪儿才使用。"""
    if "@" in text:
        return False
    parts = re.split(r"[,。;!、]", _CALENDAR.sub("@", text))
    clause = next((p for p in parts if "@" in p), "")
    # 日期以外的时长也要有旅行或住宿依据，不能把航程、培训等天数当成住几晚。
    for part in parts:
        if part == clause or not _DURATION.search(part):
            continue
        if not _STAY.fullmatch(part):
            return False
    if not _ROLE.fullmatch(clause):
        return False
    return bool(
        re.search(rf"{_CITY}|出发|入住|出行|旅行|日期|行程|我们定了", clause)
        or any(_TRIP.fullmatch(p) for p in parts)
    )


def _span(text: str, today: date) -> tuple[str, date, date] | None:
    """仅解析同一行程的唯一日期区间。省略年时不跨年推断。"""
    compact = _compact(text)
    matches = list(_CALENDAR.finditer(compact))
    rest = _CALENDAR.sub(" ", compact)
    if (
        len(matches) != 1
        or _UNCERTAIN.search(compact)
        or _UNSAFE.search(compact)
        or _relative_dates(rest, today)
        or re.search(r"\d\s+\d", text)
        or re.search(r"\d+[日号]|[第每]([0-9一二三四五六七八九十]+天|天)|另选", rest)
        or len(set(re.findall(_CITY, compact))) > 1
        or not _travel_dates(compact)
    ):
        return None
    boundaries = [date(y or today.year, m, d) for y, m, d in _calendar_days(matches[0], today)]
    durations: dict[str, int] = {}
    for token, unit in _DURATION.findall(rest):
        key = "nights" if unit in ("晚", "夜", "night", "nights") else "days"
        n = _integer(token)
        if not n or n > 31 or key in durations:
            return None
        durations[key] = n if key == "nights" else n - 1
    start = boundaries[0]
    if len(boundaries) == 2:
        kind, end = "range", boundaries[1]
    elif durations:
        kind = "nights" if "nights" in durations else "days"
        end = start + timedelta(days=durations[kind])
    else:
        return None
    if not today <= start < end or any(n != (end - start).days for n in durations.values()):
        return None
    return kind, start, end


def _dates(policy: Policy, text: str, actor: TravelRequest, today: date) -> dict[str, date]:
    span = _span(text, today)
    if not span or span[0] not in policy.spans:
        return {}
    _, start, end = span
    if actor.start_date not in (None, start) or actor.end_date not in (None, end):
        return {}
    values = {"start_date": start, "end_date": end}
    return {k: v for k, v in values.items() if getattr(actor, k) is None}


def repair(
    policy: Policy,
    text: str,
    current: TravelRequest,
    patch: ConversationRequestPatch,
    *,
    today: date,
    authorized: bool = False,
    protected: frozenset[str] = frozenset(),
) -> ConversationRequestPatch:
    """只替换已经获准且有效的一次更新。所有新增事实均回到完整原句核验。"""
    if (
        authorized is not True
        or current.revision != patch.expected_revision
        or current.segments
        or patch.set_fields.segments
        or patch.clear
        or patch.remove_hard_constraints
        or requires_confirmation(text)
        or re.search(
            r"他人的|别人的|不必写|仅供参考|不保存|别保存|只读|暂缓记录|勿|禁止|不得|不允许|拒绝记录",
            _compact(text),
        )
    ):
        return patch
    try:
        actor, changed = apply_request_patch(current, patch, today)
        city = actor.city
        if not changed or (
            city and any(not same_city(city, dest) for dest in re.findall(_CITY, _compact(text)))
        ):
            return patch
        candidate = patch
        if (
            policy.party
            and "child_ages" not in protected
            and not partial_group(text, current, patch)
        ):
            candidate, _ = recover_party(patch, text, current, DIRECT.party_actions, today=today)
            if policy.frame and candidate == patch:
                candidate, _ = recover_party(
                    patch, _frame(text), current, DIRECT.party_actions, today=today
                )
        if policy.visits and "hard_constraints" not in protected:
            proposed, additions = register(candidate, text, current, today)
            if additions:
                values = tuple(
                    dict.fromkeys((*actor.hard_constraints, *proposed.set_fields.hard_constraints))
                )
                if len(values) <= 20:
                    candidate = proposed.model_copy(
                        update={
                            "set_fields": proposed.set_fields.model_copy(
                                update={"hard_constraints": values}
                            )
                        }
                    )
        if policy.spans and _DATES.isdisjoint(protected):
            dates = _dates(policy, text, actor, today)
            if dates:
                candidate = candidate.model_copy(
                    update={"set_fields": candidate.set_fields.model_copy(update=dates)}
                )
        after, _ = apply_request_patch(current, candidate, today)
        extra = tuple(
            k
            for k in ("child_ages", "hard_constraints", "start_date", "end_date")
            if getattr(actor, k) != getattr(after, k)
        )
        if not extra or grounded_fields(candidate, extra, text, current, today=today) != extra:
            return patch
        return candidate
    except (ValueError, OverflowError):
        return patch


def report() -> dict[str, object]:
    """统一入口在反思区完成选择，随后才加载验证区。"""
    from eval.evolve.repair_replay import compare, dataset, fit

    reflection = dataset("reflection")
    selected, search = fit(reflection)
    a = compare(reflection, selected)
    validation = dataset("validation")
    if {x.source for x in reflection} & {x.source for x in validation}:
        raise ValueError("反思与验证来源重叠")
    b = compare(validation, selected)
    promote = all(
        len(x["gained_sources"]) >= 2
        and not x["lost_sources"]
        and not x["arms"]["learned"]["wrong"]
        for x in (a, b)
    )
    return dict(
        scope="injected_request_repair",
        search=search,
        reflection=a,
        validation=b,
        decision="review" if promote else "stop",
    )
