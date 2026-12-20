"""只读差异预览。旧值来自当前请求，模型必须提交相同值，新值必须在本轮原话中。"""

import re
import unicodedata
from datetime import date

from pydantic import Field

from backend.domain.travel_request import TripSegment
from backend.tools.contracts import ToolDefinition
from backend.tools.stay_window import (
    _CHANGE,
    _DATE,
    _DAY_ONLY,
    _DIGITS,
    _OTHER_ACTION,
    EVIDENCE_DEFINITION,
    EvidenceInput,
    _date_in_source,
)


class DeltaInput(EvidenceInput):
    previous_day: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


def _preview_schema() -> dict[str, object]:
    schema = DeltaInput.model_json_schema()
    schema["properties"]["mode"]["enum"] = ["prepare", "quote", "keep"]
    return schema


DELTA_DEFINITION = ToolDefinition(
    EVIDENCE_DEFINITION.name,
    "本轮核算或调整双城住宿时首先调用。改期用 prepare 展示待确认卡，仅试算用 quote，"
    "给出目标 day (YYYY-MM-DD) 和唯一边界 arrival 首城入住、transfer 换城、departure 末城离开。"
    "可选 previous_day 为当前该边界的原日期 (YYYY-MM-DD)，"
    "或 evidence 为包含调整对象和目标的本轮连续原文。"
    "核对原安排用 keep、boundary=none 并省略日期。均只读，返回逐城与合计晚数，禁止代确认。",
    _preview_schema(),
    kind="state",
)

# 全文撤回、假设或转述不能靠缩短引文绕开。交易、检索等保护不等于撤回行程变更。
_WITHDRAWAL = re.compile(
    r"(?:别|不要|不用|不想).{0,6}(?:预览|方案|确认)|先只算|只算下|只算算|不需要改|"
    r"(?:同事|家人|朋友|对方)(?:说|写|想|问)|(?:别动|别改|不动|不改)(?:行程|日期|计划)|"
    r"还是不变|保留原有(?:计划|日期|行程)|[他她]叫我|若|再把.{0,8}(?:改|定|挪)|"
    r"(?:计划|日期|行程)(?:和|与|以及|及|、)(?:订单|机票|车票).{0,6}(?:照旧|不变|别动|不动|别改)|"
    r"撤[回销消掉]|作[废罢]|反悔|无效|发错|取消(?:吧|上|刚|这|变更|改期)|请取消|更正|"
    r"不算数|不作数|不执行|忽略|转发|转述|复述|留言|转给|不是我|没同意|不同意|别执行|"
    r"假[设如定]|如果|要是|万一|也许|还没|尚未|未定|不确定|先等等|再想想|"
    r"等我(?!们)|等下|再决定|先放着|先别动我|别按|不改了|改回|改变主意|照旧[吧啊]|算了|"
    r"只(?:问|试算|想知道|是想|想问)|仅(?:供|试算)|看看下面|举例|草稿|代写|[“”「」『』\"]|"
    r"(?:(?:别|不要|勿|不可|无需|不许|不必|禁止)(?:帮我|替我)?(?:把|将|写|保存|预览|提交|出卡|给我改))|"
    r"还是(?:按|照|先|\d)|按原(?:来|计划)(?:的)?走|(?:或|还是|也可能)(?:改到|改成)?\d"
)
_LOCKED = re.compile(
    r"不变|先不动|照旧|别动|不能变|不改|不要改|不保存|不许改|先别改|保持原|维持原|不动|别改|不要动|按原计划"
)
_TRAVEL = re.compile(
    r"入住|退房|换城|转场|行程|计划|住宿|第一天|最后|离开|到达|出发|回程|返程|抵达|住进|回家|搬去|转去"
)
_OTHER_OBJECT = re.compile(r"备注|颜色|联系人|会议时间|复诊|预约|晚饭|午饭|餐厅|房型|晚餐")
_TARGET = re.compile(r"(?:改|挪|调|推迟|提前|延后|推后)(?:到|为|成|至)")
_SLOTS = ("arrival", "transfer", "departure")


def _conflict(text: str, slot: str, a: str, b: str) -> bool:
    roles = (
        rf"首日|首站入住|第一天|{a}的?入住|入住{a}|到达{a}",
        rf"换城|转场|{a}的?退房|{b}的?入住|入住{b}|去{b}|第二(?:站|城)入住|首(?:站|城)退房",
        rf"返程|回程|最后|离境|{b}的?退房|离开{b}|第二(?:站|城)退房",
    )
    for clause in re.split(r"[,。;!?]", text):
        if re.search(
            r"(?:首日|换城|回程|返程)(?:日)?(?:和|与|以及|、|及)(?:入住|换城|退房|回程|返程).{0,3}(?:改|调|挪)",
            clause,
        ):
            return True
        related = {name for name, cue in zip(_SLOTS, roles, strict=True) if re.search(cue, clause)}
        if _LOCKED.search(clause):
            if slot in related:
                return True
            if not related and not re.search(
                r"其他|其余|别的|剩下|订单|车票|机票|酒店|头尾|两头|首尾", clause
            ):
                return True
            if re.search(r"(?:订单|机票|车票)(?:和|与|、|及)(?:入住|退房|行程|日期|计划)", clause):
                return True
        if _TARGET.search(clause) and related and related != {slot}:
            return True
    return False


def _scope(source: str, current: date, day: date, left: TripSegment, right: TripSegment) -> str:
    """保留整条消息的撤回与约束。只缩小明确保留的旧值和非住宿事件的日期作用域。"""

    def unchanged(m: re.Match[str]) -> str:
        token = m[1]
        if any(
            d != current and _date_in_source(token, token, d, d)
            for d in (left.arrive, right.arrive, right.depart)
        ):
            return "原值" + token
        return m[0]

    source = re.sub(r"(?:雪|雨|雾|风|台风)还没", "天气尚无", source)
    source = re.sub(
        r"(?<!和)(?:订的东西|订过的|已经订的|已订的)(?=(?:都|全)?(?:别动|不动|照旧|不改))",
        "订单",
        source,
    )
    source = re.sub(r"(?:不要|别)改订(?=[,。;!?]|$)", "订单别动", source)
    if current == right.arrive:
        source = source.replace("来回日期不变", "首尾不变")
    source = re.sub(r"还是((?:\d{4}年)?(?:\d{1,2}月)?\d{1,2}[日号])", unchanged, source)
    if re.search(r"(?:请|帮我|直接|就|把|现在).{0,30}(?:改|更新|调整|挪|推迟|提前)", source):
        source = re.sub(r"只想知道(?=(?:改完|调整后|修改后).{0,18}(?:晚|夜))", "请报告", source)
    source = re.sub(
        r"(?:前面|后面|头尾|两头|首尾)(?:两个日期|的日期)?(?:都)?(?:不变|保持原样|不动)",
        r"其他不变",
        source,
    )
    # 独立的课程、活动等改时间不能成为住宿目标，更不参与“从旧值改到新值”的配对。
    parts = re.split(r"([,。;!?])", source)
    for i in range(0, len(parts), 2):
        piece = parts[i]
        if (
            re.search(
                r"活动|课程|集合|开会|演出|航班|开场|比赛|预约|面试|会议|上课|课|观测|下水|闭馆",
                piece,
            )
            and not re.search(r"入住|退房|换城|住宿|行程|计划|返程|回程|离开", piece)
            and not _date_in_source(source, piece, current, day)
        ):
            parts[i] = _DATE.sub("时间", _DAY_ONLY.sub("时间", piece))
        if (
            not (
                _WITHDRAWAL.search(piece)
                or _CHANGE.search(piece)
                or re.search(r"别|不要|不要动|不许|不改|确认|出卡|预览|改期|行程|订单|计划", piece)
            )
            and re.search(r"(?:照旧|不变|不动)$", piece)
            and not _date_in_source(source, piece, current, day)
            and not _date_in_source(source, piece, current, current)
            and any(
                _date_in_source(source, piece, d, d)
                for d in (left.arrive, right.arrive, right.depart)
                if d != current
            )
        ):
            parts[i] = "其他" + piece
        if (
            i >= 2
            and re.fullmatch(r"(?:这部分|这些)?(?:不改|不变|不动|照旧)", piece)
            and any(
                d != current and _date_in_source(source, parts[i - 2], d, d)
                for d in (left.arrive, right.arrive, right.depart)
            )
            and not _date_in_source(source, parts[i - 2], current, day)
        ):
            parts[i] = "其他" + piece
    return "".join(parts)


def eligible_delta(
    text: str, args: DeltaInput, left: TripSegment, right: TripSegment, *, focused: bool = False
) -> bool:
    if args.mode not in ("prepare", "quote") or args.boundary not in _SLOTS or not args.day:
        return False
    current = (left.arrive, right.arrive, right.depart)[_SLOTS.index(args.boundary)]
    if str(current) != args.previous_day:
        return False
    day = date.fromisoformat(args.day)
    source = "".join(unicodedata.normalize("NFKC", text).split())
    if len(source) > 4096 or not source or day in (left.arrive, right.arrive, right.depart):
        return False
    if args.evidence is not None and (
        args.evidence not in text
        or not _date_in_source(
            source, "".join(unicodedata.normalize("NFKC", args.evidence).split()), current, day
        )
    ):
        return False
    if not _date_in_source(source, source, current, day) or re.search("明年|去年|后年", source):
        return False
    if any(
        int(y.translate(_DIGITS)) != current.year
        for y in re.findall(r"([\d零〇一二三四五六七八九]{4})年", source)
    ):
        return False
    if focused:
        source = _scope(source, current, day, left, right)
    # 明确提供的旧值、目标值必须和差异匹配。不能借用背景事件或其他日期。
    for marker in re.finditer(r"原定|从|由|" + _TARGET.pattern, source):
        tail = source[marker.end() :]
        token = _DATE.match(tail) or _DAY_ONLY.match(tail)
        if not token:
            continue
        expected = day
        if marker[0] == "原定":
            if not re.match(r"(?:换城|入住|退房|离开|出发)", tail[token.end() :]):
                continue
            expected = current
        elif marker[0] in ("从", "由"):
            if not _TARGET.match(tail, token.end()):
                continue
            expected = current
        if not _date_in_source(tail, token[0], current, expected):
            return False
    if args.mode == "quote":
        return True
    if not focused and (
        _WITHDRAWAL.search(source)
        or _conflict(source, args.boundary, re.escape(left.city), re.escape(right.city))
    ):
        return False
    # 不从订单禁令、备注等无关事项推断改期。模型选边界，服务端不猜日期。
    return any(
        _CHANGE.search(clause)
        and not _OTHER_OBJECT.search(clause)
        and (_TRAVEL.search(clause) or left.city in clause or right.city in clause)
        for clause in re.split(r"[。;!?]", _OTHER_ACTION.sub("", source))
    )


def matches_delta(text: str, args: DeltaInput, left: TripSegment, right: TripSegment) -> bool:
    return eligible_delta(text, args, left, right, focused=True) and bound_target(
        text, args, left, right
    )


def bound_target(text: str, args: EvidenceInput, left: TripSegment, right: TripSegment) -> bool:
    """差异、引文与旧参数都要核对目标动作，阻止旁路。"""
    if args.boundary not in _SLOTS or not args.day:
        return False
    source = "".join(unicodedata.normalize("NFKC", text).split())
    if args.mode == "prepare" and re.search(
        r"别跟着改|(?:计划|行程|订单|所有日期)(?:一概|都)?保持原样|日期都不动|不用再改|先不要变",
        source,
    ):
        return False
    a, b = re.escape(left.city), re.escape(right.city)
    cues = {
        "arrival": r"(?:首日|第一天|首晚|首站入住|首城入住|起始|开始日|抵达日|到达日|"
        r"出发日|去程|开始记|第一晚|入境)|"
        rf"{a}(?:(?!退房).){{0,5}}(?:入住|住进|住下|抵达|到达)|"
        rf"(?:抵达|入住|住进|到达|到|去){a}",
        "transfer": r"换城|换地方|转场|转城|第二(?:城|站)入住|首(?:城|站)退房|"
        rf"{a}.{{0,5}}退房|退{a}|{b}.{{0,5}}入住|"
        rf"(?:去|转|搬到|住|住进|入住|前往|往|搬去|换住){b}|"
        rf"从{a}.{{0,6}}(?:走|离开|出发)",
        "departure": r"离开日|末日|最后|最终退房|末站|第二(?:城|站)退房|"
        r"回程|返程|回国|回家|离境|结束日|"
        rf"{b}.{{0,6}}(?:退房|离开|出发|走|回去)|离开{b}|退{b}",
    }
    day = date.fromisoformat(args.day)
    current = (left.arrive, right.arrive, right.depart)[_SLOTS.index(args.boundary)]
    if day in (left.arrive, right.arrive, right.depart) or len(source) > 4096:
        return False
    if args.mode == "prepare":
        scope = _scope(source, current, day, left, right)
        if _WITHDRAWAL.search(scope) or _conflict(scope, args.boundary, a, b):
            return False
        if re.search(
            r"(?:不|无需|勿|暂缓|别|禁止).{0,5}(?:出卡|发卡|给卡|弹卡|出确认|确认卡|确认按钮|提交)"
            r"|先算一下|先取消(?:了|吧)?(?:[,。;!?]|$)",
            source,
        ):
            return False
        if (
            re.search(r"头尾|首尾|两头", source)
            and args.boundary != "transfer"
            and re.search(r"(?:头尾|首尾|两头).{0,6}(?:不变|保持原样|不动|别动|照旧)", source)
        ):
            return False
        for clause in re.split(r"[,。;!?]", source):
            bare = re.sub(
                r"^(?:还有|另|也可能|或者?|也可以)(?:一?个)?(?:日期)?(?:是|为)?", "", clause
            )
            if (_DATE.fullmatch(bare) or _DAY_ONLY.fullmatch(bare)) and not _date_in_source(
                source, bare, current, day
            ):
                return False
    # 绑定到包含目标日的短句。只在紧邻修改指令、同句未指明其他边界时借用前半句。
    for sentence in re.split(r"[。;!?]", source):
        prior = ""
        for part in sentence.split(","):
            if (
                part
                and (_DATE.search(part) or _DAY_ONLY.search(part))
                and _date_in_source(source, part, current, day)
            ):
                if re.search(r"同事|他人|朋友|同伴|他自己|她自己", part) and not re.search(
                    r"我|我们|咱们", part
                ):
                    continue
                if re.search(cues[args.boundary], part):
                    return True
                if (
                    not any(re.search(pattern, part) for pattern in cues.values())
                    and re.search(cues[args.boundary], prior)
                    and _CHANGE.search(part)
                    and not _OTHER_OBJECT.search(part)
                ):
                    return True
                if (
                    not any(re.search(pattern, part) for pattern in cues.values())
                    and re.search(r"(?:从|由|把)", part)
                    and _TARGET.search(part)
                    and _date_in_source(part, part, current, current)
                    and not _OTHER_OBJECT.search(part)
                ):
                    return True
            if not re.fullmatch(r"(?:原定|原来|原本)(?:\d+月)?\d+[号日]?", part):
                prior = part
    return False
