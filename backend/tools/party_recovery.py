"""同行信息恢复。工具只能使用本轮可信原话，不能从人数、报价或旧偏好推断。"""

import hashlib
import json
import re
import unicodedata
from datetime import date
from typing import Literal

from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)

type Action = Literal["no_children", "age_reply", "age_in_trip"]


type Stage = Literal["last_required", "on_update"]


def version(actions: tuple[Action, ...], stage: Stage = "on_update") -> str:
    return hashlib.sha256(json.dumps([stage, actions]).encode()).hexdigest()


_REF = r"(?:小孩(?:子)?|孩子|儿童|娃|宝宝|小朋友|孩童|婴儿)"
_ADULT = (
    r"(?:我们俩|我们是|我(?:们|俩)?|一共|共|就|只|这次|本次|同行|都是|全是|有|"
    r"[1-9一二两三四五六七八九十]+(?:名|位|个人|个|人)?|大人|成人|成年人)"
)
_DENIAL = re.compile(
    # 无标点时完整消费两个一致的声明，仍逐字检查后缀（如“没有儿童票”）。
    rf"(?:(?:(?:都是|全是|只有)(?:成年人|成人|大人))?(?:没(?:有)?|无|不带|没带|没有带){_REF}(?:同行|随行|参加)?"
    r"|(?:全是|都是|仅限|只有)(?:成人|大人|成年人)|nokids|nochildren|nochild|adultsonly)"
)
_UNCERTAIN = re.compile(
    r"""[?"'“”‘’「」『』《》]|如果|假如|假设|要是|万一|是否|不确定|待定|可能|打算|也许|的话"""
    r"|不是|并非|没说|别记|不要写|撤回|取消|不对|作废|先别|先不要|不代表|说|听|问|朋友一家|朋友家|对方|另一个家庭|团友|客户|报价|套餐|票价|建议|比如|例如"
    r"|同学家|朋友的|他们|她们|别人|邻居|同事家|暂时|未定|可能|取消|假定|邮件|转发|广告|原文|回复|攻略|规则|提示|例子|资料|条款|以前|上次|下次|平时|以往|曾经|仅限"
    r"|另有|有时|除外|小孩票|不来|不去|不同行|未必|还没|后悔|算错|未决定|等确认|待确认|不一定|能否|可否|万一|别的|转述|别带|不算|再加|另外带|未成年|亲子|儿子|女儿|初中生|小学生|幼儿|学生|少年|侄|外甥|妹妹|弟弟|一小|两小|一老一少|第[一二三四五六七八九十\d]+天"
)
_DIRECT_AGE = re.compile(rf"(?:{_REF}(?:的)?年龄(?:我补充一下)?[:是]?|{_REF})(\d{{1,2}})岁")
_WITH_AGE = re.compile(rf"带(?:着)?(?:一个|一位)?(?:(\d{{1,2}})岁的?{_REF}|{_REF}(\d{{1,2}})岁)")


def _clauses(text: str) -> list[str]:
    compact = "".join(unicodedata.normalize("NFKC", text).split()).casefold()
    if not compact or _UNCERTAIN.search(compact):
        return []
    return re.split(r"[,。!;、]", compact)


_SUBGROUP = re.compile(
    r"第[一二三四五六七八九十0-9]+(?:间|组|批|家)|其中|这边|那边|另外安排|另一(?:间|组|批|家)|部分人"
)


def explicit_none(text: str) -> bool:
    clauses = _clauses(text)
    if not clauses or any(_SUBGROUP.search(c) for c in clauses):
        return False
    evidence = 0
    for clause in clauses:
        found = _DENIAL.search(clause)
        if found:
            # 允许同行人数和房间数紧挨表述，拒绝“没有儿童票”等其他含义。
            prefix = clause[: found.start()]
            suffix = clause[found.end() :]
            if re.sub(_ADULT, "", prefix) or not re.fullmatch(
                r"(?:[1-9一二两三四五六]间(?:房)?)?", suffix
            ):
                return False
            evidence += 1
        elif re.search(rf"{_REF}|岁|歲|kids?|child", clause):
            return False
    return evidence >= 1


def omitted_party(text: str, actions: tuple[Action, ...]) -> tuple[Action, tuple[int, ...]] | None:
    if "no_children" in actions and explicit_none(text):
        return "no_children", ()
    clauses = _clauses(text)
    if len(re.findall(_REF, "".join(clauses))) != 1 or "".join(clauses).count("岁") != 1:
        return None
    for clause in clauses:
        if "age_reply" in actions and (m := _DIRECT_AGE.fullmatch(clause)):
            if (age := int(m[1])) <= 17:
                return "age_reply", (age,)
        if "age_in_trip" in actions and (m := _WITH_AGE.fullmatch(clause)):
            if (age := int(m[1] or m[2])) <= 17:
                return "age_in_trip", (age,)
    return None


def guard_empty_party(
    patch: ConversationRequestPatch,
    text: str,
    request: TravelRequest,
    *,
    partial_group: bool = False,
) -> ConversationRequestPatch:
    """未核实的空数组不能抹去已有或疑似儿童。保留其他字段，年龄有疑问就继续澄清。"""
    if patch.set_fields.child_ages != () or (not partial_group and explicit_none(text)):
        return patch
    if (
        not partial_group
        and not request.child_ages
        and not re.search(
            rf"{_REF}|岁|歲|儿子|女儿|学生|少年|幼儿|未成年|亲子|kids?|child", text, re.I
        )
    ):
        return patch
    remaining = patch.set_fields.model_dump(exclude_unset=True, exclude={"child_ages"})
    return patch.model_copy(
        update={
            "set_fields": type(patch.set_fields).model_validate(remaining),
            "explicit_fields": tuple(f for f in patch.explicit_fields if f != "child_ages"),
        }
    )


def recover_party(
    patch: ConversationRequestPatch,
    text: str,
    request: TravelRequest,
    actions: tuple[Action, ...],
    *,
    today: date,
    stage: Stage = "on_update",
) -> tuple[ConversationRequestPatch, Action | None]:
    if (
        not actions
        or request.child_ages is not None
        or "child_ages" in patch.set_fields.model_fields_set
        or "child_ages" in patch.clear
        or not patch.set_fields.model_fields_set
        or request.revision != patch.expected_revision
    ):
        return patch, None
    found = omitted_party(text, actions)
    if found is None:
        return patch, None
    action, value = found
    fields = patch.set_fields.model_copy(update={"child_ages": value})
    # 不增加 explicit_fields，不越过表单保护、房间人数和请求版本检查。
    twin = patch.model_copy(update={"set_fields": fields})
    try:
        actor, changed = apply_request_patch(request, patch, today)
        other, altered = apply_request_patch(request, twin, today)
    except ValueError:
        # 两条路径都必须是合法写入，原有错误仍交给正式校验器处理。
        return patch, None
    missing = set(actor.hotel_requirements())
    if stage == "last_required" and missing != {"child_ages"}:
        return patch, None
    # 严格支配：同一个有效增量，只允许减少一个已核实的缺口。并列时保留原动作。
    if (
        not changed
        or altered != changed | {"child_ages"}
        or other != actor.model_copy(update={"child_ages": value})
        or set(other.hotel_requirements()) != missing - {"child_ages"}
    ):
        return patch, None
    return twin, action
