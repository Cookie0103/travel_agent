"""只处理漏掉的明确无儿童声明。保留问号所属分句，其他每句均需通过整句检查。"""

import re
from datetime import date

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from backend.domain.commitments import stated_visits
from backend.domain.travel_request import CITY_ALIASES, ConversationRequestPatch, TravelRequest
from backend.tools.grounding import _TRANSPORT, _compact, _display_audience, _integer, _pace_clause
from backend.tools.party_recovery import explicit_none, recover_party


class PartyProgram(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    weather: StrictBool = False
    planning: StrictBool = False
    collective: StrictBool = False
    details: StrictBool = False
    # 历史配置序列化保持原样。
    audience: StrictBool = Field(default=False, exclude_if=lambda value: not value)


_NUM = r"(?:[1-9]|1[0-2]|[一二两三四五六七八九]|十[一二]?)"
_CITY = (
    "(?:" + "|".join(map(re.escape, sorted(set(CITY_ALIASES) | set(CITY_ALIASES.values())))) + ")"
)
_ADULT = r"(?:成年人|大人|成人)"
_PEOPLE = rf"(?P<n>{_NUM})(?:(?:个|位|名)?(?:{_ADULT}|人)|位|个)"
_PAIR = r"(?:我(?:和|与|跟)(?:妻子|丈夫|老婆|老公|爱人|太太|伴侣|男朋友|女朋友)|我俩|我们俩)"
_US = rf"(?:{_PAIR}|我们)"
_PARTY_SIZE = re.compile(
    r"([0-9一二两三四五六七八九十]{1,4})(?:个|位|名)?(?:成年人|大人|成人|人|位|口)"
)
_NONE = r"(?:没(?:有)?|没带|没有带|无|不带)(?:小孩(?:子)?|孩子|儿童|娃|宝宝|小朋友)(?:同行|随行)?"
_ALL = (
    rf"(?:(?:都是|全是|均为|全为|只有|全部是|全员){_ADULT}|(?:全员|都|均|全都)(?:已经|已)?成年了?)"
)
_ROOM = rf"{_NUM}间房?"
_DECLARATION = re.compile(
    rf"(?:本次|这次|同行|此次)?(?:{_US})?(?:本次|这次)?(?:{_PEOPLE})?(?P<fact>{_NONE}|{_ALL}(?:{_NONE})?)(?:{_ROOM})?"
)
_COUNT = re.compile(rf"(?:我|我们)?{_PEOPLE}(?:{_ROOM})?")
_HAS_DATE = r"(?=[\d月/日号-]*[月/日号-])"
_DATE = r"(?:\d{1,2}月)?\d{1,2}[日号]?"
_TRIP = re.compile(
    rf"(?:(?:我)?(?:下周)?(?:想去|去|来)?{_CITY}(?:玩|住)?(?:{_NUM}(?:日游|天|晚|周)(?:{_NUM}晚)?)?)"
    rf"|{_HAS_DATE}{_DATE}(?:到|至){_DATE}|{_ROOM}|{_US}|(?:坐)?(?:地铁|电车|公共交通)(?:就行|为主)?|节奏标准就行"
)
# 只放行结构确定的日期、交通、节奏等补充信息，不接受任意自由文本。
_WHEN = r"(?:\d{1,2}[月/-])?\d{1,2}[日号]?"
_DETAIL = re.compile(
    rf"{_CITY}?{_HAS_DATE}{_WHEN}(?:到|至|~|-){_WHEN}"
    rf"|{_HAS_DATE}{_WHEN}在{_CITY}(?:只)?(?:逛|玩|游)(?:一|1)天"
    rf"|(?:随便|主要)?(?:乘|坐|乘坐)?(?:{'|'.join(_TRANSPORT.values())})(?:为主|都行)?"
    r"|节奏(?:慢|快)(?:一些|一点|点)?|我(?:和|与|跟)朋友"
)
_ASK = r"(?:请问|请|先|能否|能|可以|麻烦)?(?:帮我|帮我们)?"
_WEATHER = re.compile(
    rf"{_ASK}(?:查一下|看看|看一下)?{_CITY}?(?:今天|明天|那天|当天|这几天)?"
    r"(?:天气(?:如何|怎么样|好吗|不确定|预报)?|有没有(?:雨雪|雨|雪|降雨|降雪)|(?:会|会不会|可能|要)?(?:下雨|有雨|下雪|降雨))(?:吗)?[?]?"
    r"|(?:如果|要是)?(?:下雨|雨天)(?:的话)?(?:就|请)?(?:安排|换成|改成|给个)室内(?:活动|景点|备选)?"
)
_PLAN = re.compile(
    rf"{_ASK}(?:怎么)?(?:规划|排|安排|推荐|找|查)(?:一下|个|一个|几家|几间)?"
    rf"{_CITY}?(?:(?:{_NUM}(?:天|晚))?(?:行程|酒店|住宿|旅行计划|路线)|{_NUM}日游)(?:吗)?[?]?"
)
_CONFLICT = re.compile(
    r"儿童|孩子|小孩|亲子|婴儿|幼儿|小朋友|宝宝|娃|子女|儿子|女儿|未成年|小学生|少年|岁|歲|kids?|child",
    re.I,
)


def party_statement(text: str, current: TravelRequest, patch: ConversationRequestPatch) -> str:
    """只为同行判断剥离已核实的末句展示委托。其他工具始终使用完整原话。"""
    fields = patch.set_fields
    adults = fields.adults or current.adults
    if (
        not adults
        or len(text) > 280
        or current.revision != patch.expected_revision
        or current.child_ages is not None
        or "child_ages" in fields.model_fields_set
        or (current.adults and fields.adults and current.adults != fields.adults)
        or patch.clear
        or patch.remove_hard_constraints
        or any(
            _CONFLICT.search(v)
            for state in (current, fields)
            for v in (*state.hard_constraints, *state.soft_constraints)
        )
    ):
        return text
    statement = _display_audience(text, adults)
    if statement == text or not explicit_none(statement):
        return text
    # “……必须去”须符合现有必去地点语法，不能把附加的同行者吞进地名。
    for part in re.split(r"[,、。!]", statement):
        if part.endswith("必须去") and (not stated_visits(part) or _CONFLICT.search(part)):
            return text
    return statement


def partial_group(text: str, current: TravelRequest, patch: ConversationRequestPatch) -> bool:
    """两个人的陈述不能覆盖未说明身份的同行者，数字只作否决条件。"""
    compact = _compact(text)
    if current.child_ages and patch.set_fields.child_ages == ():
        # 清空已知儿童要求整个输入可解释为全团声明，不能只检查含“没有小孩”的片段。
        return bool(re.search(_PAIR, compact)) or not _evidence(
            text, current.adults, PartyProgram(collective=True, details=True)
        )
    if not re.search(_PAIR, compact):
        return False
    return any(n is not None and n != 2 for n in (current.adults, patch.set_fields.adults)) or any(
        _integer(m[1]) != 2 for m in _PARTY_SIZE.finditer(compact)
    )


def _evidence(text: str, adults: int | None, program: PartyProgram) -> str:
    compact = _compact(text)
    if not compact or len(compact) > 280:
        return ""
    witness = ""
    # 问号不能删掉。只允许独立天气、规划问句，绝不把“没孩子？”当陈述。
    for part in re.split(r"[,。!;:、]|(?<=[?])", compact):
        if not part:
            continue
        fact = _DECLARATION.fullmatch(part)
        count = fact or _COUNT.fullmatch(part)
        if count and count["n"]:
            observed = _integer(count["n"])
            if adults is not None and observed != adults:
                return ""
            adults = observed
        if fact:
            if witness or not (program.collective or explicit_none(part)):
                return ""
            # 只在整句与本人同行全称语法相符后，把“均为成年人”等别称归一。
            witness = fact["fact"] if explicit_none(fact["fact"]) else "都是成人"
        elif not (
            count
            or _TRIP.fullmatch(part)
            or program.details
            and (_DETAIL.fullmatch(part) or _pace_clause(part))
            or program.weather
            and _WEATHER.fullmatch(part)
            or program.planning
            and _PLAN.fullmatch(part)
        ):
            return ""
    return witness


def recover_clause(
    patch: ConversationRequestPatch,
    text: str,
    current: TravelRequest,
    today: date,
    program: PartyProgram,
) -> tuple[ConversationRequestPatch, bool]:
    """仅在旧恢复器未执行且原动作未被儿童保护拒绝时调用，不增加 explicit_fields。"""
    fields = patch.set_fields
    if (
        not (program.weather or program.planning or program.collective)
        or partial_group(text, current, patch)
        or patch.clear
        or patch.remove_hard_constraints
        or (current.adults and fields.adults and current.adults != fields.adults)
        or current.child_ages is not None
        or fields.child_ages is not None
        or any(
            _CONFLICT.search(value)
            for source in (current, fields)
            for value in (*source.hard_constraints, *source.soft_constraints)
        )
    ):
        return patch, False
    fact = _evidence(text, fields.adults or current.adults, program)
    if not fact:
        return patch, False
    # 原恢复器再次检查两条路径合法、版本一致、只减少一个缺口，有问题就放弃。
    result, action = recover_party(patch, fact, current, ("no_children",), today=today)
    return result, action == "no_children"
