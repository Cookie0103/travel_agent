"""P337 未命中时的独立候选。只分离可穷举的营业时间从句，不改用户原话和来源校验。"""

import re
import unicodedata
from datetime import date

from pydantic import BaseModel, ConfigDict, StrictBool

from backend.domain.commitments import names, register, stated_visits
from backend.domain.travel_request import CITY_ALIASES, ConversationRequestPatch, TravelRequest


class ClauseProgram(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    hours: StrictBool = False
    insist: StrictBool = False
    certain: StrictBool = False


_TIME = r"(?:具体|当天|实际)?(?:营业|开门|开馆|开放|闭馆|关门|开园|闭园)时间"
_UNKNOWN = r"(?:我)?(?:还|暂时|尚)?(?:不确定|不太确定|不清楚|未定|没确认|待确认|待核实|可能有变)"
_CHECK = r"(?:请|麻烦)?(?:帮我)?(?:确认|核实|查|核对)(?:一下|下)?"
_HOURS = re.compile(
    rf"(?:但|不过|只是|另外)?(?:{_TIME}{_UNKNOWN}|{_UNKNOWN}{_TIME}|{_CHECK}{_TIME})"
)
_NUMBER = r"(?:[0-9]{1,2}|[一二三四五六七八九十两]{1,3})"
_CITY = "|".join(map(re.escape, sorted(set(CITY_ALIASES) | set(CITY_ALIASES.values()))))
_LOGISTICS = re.compile(
    rf"(?:(?:{_CITY})市?)?{_NUMBER}(?:天|晚)(?:{_NUMBER}晚)?"
    rf"|{_NUMBER}(?:个大人|人|间房)|{_NUMBER}月{_NUMBER}[日号]"
)
# 名称内部出现选择、叙述、动作、时间或条件词时，不能把整句登记成地点名。
_MIXED = re.compile(
    r"去|的|但|而|还是|换|几|谁|哪|你|天气|时间|允许|同伴|要求|介绍|写|以后|下回|打算|肯定|有空"
)
_DIRECT = re.compile(r"(?:我|我们)?(坚持去|一定去)(.+)")
_VETO = re.compile(
    r"""[?'"“”‘’「」『』《》]|如果|除非|假设|万一|要是|等我|暂不|别|取消|放弃|撤回|"""
    r"上次|下次|朋友|家人|攻略|说|引用|举例|不一定|不坚持|不去|不想|未必|备选|或者"
)


def _clause(text: str, program: ClauseProgram) -> str:
    compact = "".join(unicodedata.normalize("NFKC", text).split()).rstrip("。!")
    if not compact or len(compact) > 220 or _VETO.search(compact):
        return ""
    visit = ""
    extra = hours = False
    for part in re.split("[,;。!]", compact):
        if hours and re.fullmatch(_CHECK, part):
            continue
        if program.hours and _HOURS.fullmatch(part):
            extra = hours = True
            continue
        if _LOGISTICS.fullmatch(part):
            continue
        # 只接受一个独立的必去从句。陌生限定语、同时提到多处意图时放弃。
        if visit:
            return ""
        match = _DIRECT.fullmatch(part)
        if match and (program.insist if match[1] == "坚持去" else program.certain):
            visit = f"必去：{match[2]}"
            extra = True
        elif program.certain and part.endswith("一定去"):
            visit = f"必去：{part.removesuffix('一定去')}"
            extra = True
        else:
            visit = part
        places = stated_visits(visit)
        if len(places) != 1 or len(places[0]) > 12 or _MIXED.search(places[0]):
            return ""
        # 地点前没有“去”分隔时，“票便宜清水寺”一类前置条件易粘到名称。
        # 无目录实体证据的后置标记只尝试短名，宁可漏掉长名也不代用户推断。
        if part.startswith(places[0]) and len(places[0]) > 3:
            return ""
    return visit if extra else ""


def recover_clause(
    patch: ConversationRequestPatch,
    text: str,
    current: TravelRequest,
    today: date,
    program: ClauseProgram,
) -> tuple[ConversationRequestPatch, tuple[str, ...]]:
    """仅给原登记器补充有明确对象的别名表达。调用者仍以完整 text 做 grounded_fields。"""
    if (
        patch.remove_hard_constraints
        or patch.clear
        or not (program.hours or program.insist or program.certain)
    ):
        return patch, ()
    clause = _clause(text, program)
    if not clause or names(patch.set_fields.hard_constraints) - names(current.hard_constraints):
        return patch, ()
    return register(patch, clause, current, today)
