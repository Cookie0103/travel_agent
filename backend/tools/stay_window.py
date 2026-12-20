"""隔离评测用的两城住宿日期工具。服务端从当前条件重建两段，模型只能指定一个边界。"""

import re
import unicodedata
from dataclasses import replace
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.domain.execution import RunContext
from backend.domain.travel_request import (
    ConversationRequestPatch,
    RequestPatch,
    TravelRequest,
    TripSegment,
    apply_request_patch,
    same_city,
)
from backend.services.common import ServiceError
from backend.services.travel import TravelService, require_revision
from backend.tools.contracts import ToolDefinition, ToolResult
from backend.tools.order_scope import bind_date, preview_clauses, references
from backend.tools.stay_terms import StayTerms


class StayInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)
    mode: Literal["apply", "quote", "keep", "prepare"]
    boundary: Literal["arrival", "transfer", "departure", "none"]
    day: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")

    @model_validator(mode="after")
    def consistent(self) -> "StayInput":
        keep = self.mode == "keep"
        if (self.boundary == "none") != keep or (self.day is None) != keep:
            raise ValueError("仅核对原安排时省略日期并指定 none")
        return self


DEFINITION = ToolDefinition(
    "resolve_stay_dates",
    "本轮仅核算或调整已存两城住宿日期时首先调用，自动保留旧待办。"
    "明确要求现在改表才用 apply；假设或只算用 quote，二者给出变动后的 day (YYYY-MM-DD) "
    "和唯一边界 arrival 首城入住、transfer 换城、departure 末城离开。"
    "prepare 可将一个待确认的日期变动及晚数交给用户复核，未写入。禁止代确认。"
    "核对原安排用 keep、boundary=none，省略 day。返回两城晚数与合计后直接回答。",
    StayInput.model_json_schema(),
    kind="state",
)


# 只有只读预览和试算接收原文证据。截图或模型的解释不能代替用户原话。
class EvidenceInput(StayInput):
    evidence: str | None = Field(default=None, min_length=1, max_length=512)


EVIDENCE_DEFINITION = ToolDefinition(
    DEFINITION.name,
    DEFINITION.description + " prepare/quote 可选 evidence 为本轮用户连续原文，复杂或多日期时请提供"
    "包含调整对象与目标日期的原句。不能摘背景或改写。仅预览，不能凭引文写入。",
    EvidenceInput.model_json_schema(),
    kind="state",
)

# 日期必须带月，拒绝只说日号时让模型猜测月份。先把汉字数字限于日期位置做转换。
_NUMBER = r"(?:\d{1,2}|[一二三]?十[一二三四五六七八九]?|[一二三四五六七八九])"
_DATE = re.compile(
    rf"(?<![\d零〇一二三四五六七八九十])(?:([\d零〇一二三四五六七八九]{{4}})[年./-])?"
    rf"({_NUMBER})[月./-]({_NUMBER})(?![\d十])[日号]?"
)
_DIGITS = str.maketrans("零〇一二三四五六七八九", "00123456789")
# 只有完整的改期指令可以直接写入。# 表示已核对的同一边界，@ 表示唯一日期。
_REQUEST = r"(?:麻烦|劳驾|请|帮我|帮忙|替我|给我|现在|直接|马上|立刻|正式|只|就|把|将|你){1,8}"
_SLOT = (
    r"(?:行程[表单]?|计划|表格?|原来|原定|原行程|我这趟)?[里上]?的?(?:从)?#"
    r"(?:日?(?:和|、|及|到|再|然后|连同)(?:去|这趟|整趟|旅行|行程)?#)?"
    r"的?(?:日子|日期|时间|日|那天|这天|那一天|这一天)?(?:都|一起|同步|正式)?"
)
_SET = r"(?:更改|修改|改|调整|调|挪|换|推迟|提前|更新|填)(?:到|成|为|至|在)"
_COMMAND = re.compile(
    rf"(?:(?:行程里)?{_REQUEST}(?:{_SLOT}{_SET}|(?:修改|更改|调整|更新){_SLOT}(?:到|成|为|至)?)"
    rf"|{_SLOT}{_REQUEST}{_SET})@(?:吧|啊|哈)?"
)
_SAVE = re.compile(
    rf"{_REQUEST}(?:把(?:这个|该)?日期)?(?:写入行程|写进行程|更新日期|保存日期|存好)"
)

# 写入前逐句检查上下文。没有完整识别的条件、转述或补充要求一律交由预览确认。
_PARTNER = r"(?:同事|同伴|家人|长辈|朋友)"
_BACKGROUND = re.compile(
    r"(?:我(?:们)?的?)?(?:航班|飞机|车次|列车|会议)(?:临时|突然|已经|已|又|被){0,2}"
    r"(?:取消|延误|晚点|停运|改期)了?|(?:修路|改签|堵车)了"
    r"|(?:假期|休假|请假)(?:已经|已)?(?:批准|批下)了|(?:酒店|车票|机票)还没订"
    rf"|(?:我们?)?(?:已经|已)?(?:[跟和向]{_PARTNER}(?:核实|确认)|问过{_PARTNER})了"
    r"|你好|辛苦了|谢谢|多谢"
)
_SKIP = r"(?:别|勿|不要|不用|无需|不必|不)"
_RESOURCE = r"(?:车票|机票|酒店|住宿|交通|房|车|票|明细|订单)"
_NO_SEARCH = re.compile(
    rf"(?:也|先|暂时)?(?:{_RESOURCE})?(?:{_SKIP}(?:帮我|替我|再|去)?"
    rf"(?:查|搜|预订|订|代订|找房)(?:{_RESOURCE})?){{1,2}}|{_RESOURCE}我自己(?:查|订|处理)"
)
_UNCHANGED = (
    r"(?:其他|其它|其余|别的|剩下的)(?:条件|安排|部分|日期|时间)?"
    r"|原来的房型|[机车船]票|酒店订单|订单|票和房|#(?:[和及、]#)?"
)
_LOCK = rf"{_SKIP}(?:改动|改|动|调整)"
_PRESERVE = re.compile(
    rf"(?:{_UNCHANGED})(?:都|一律)?(?:不变|照旧|{_LOCK})|{_LOCK}(?:{_UNCHANGED})"
)
_NIGHTS = re.compile(
    r"(?:请|麻烦|帮我|给我|再|顺便|改完|改后){0,4}(?:告诉我|算算|[报说算]一?下)?"
    r"(?:两地|两城|两边|每个城市|甲地(?:[和、及]乙地)?|乙地(?:[和、及]甲地)?)?"
    r"(?:各|分别|合计|总计|共计|一共|总共|共|加起来)?(?:住|有|算)?"
    r"(?:(?:几|多少)(?:晚|夜|宿|天)|晚数)(?:[和、及](?:总数|合计几晚|总共几晚))?(?:呢|了)?\??"
)


def _number(token: str) -> int:
    first, ten, last = token.translate(_DIGITS).partition("十")
    return int(first or 1) * 10 + int(last or 0) if ten else int(first)


# 只识别独立、明确的保护对象。不能把“别动订单和计划”截断成“别动订单”。
_ORDER_NOUN = (
    r"(?:已经?订的(?:东西|房|票)|订的东西|"
    r"(?:酒店|住宿|机票|车票|船票)?订单|机票|船票|车票|酒店|票和房)"
)
_ORDERS = rf"{_ORDER_NOUN}(?:(?:和|、|及){_ORDER_NOUN}){{0,3}}"
_ORDER_LOCK = r"(?:都|也|一律)?(?:不用|别|不要|不)(?:改动|动|修改|改订?|操作|碰)"
_ORDER_CLAUSE = re.compile(
    rf"(?:也|你|请|先|更|现有|已有|原有)?(?:{_ORDERS}先?{_ORDER_LOCK}|{_ORDER_LOCK}{_ORDERS}(?:或下单)?|不要改订)(?:了|啊)?"
)
_PREVIEW_VETO = re.compile(
    r"撤掉|(?:这条|这次|上述|上面|变更|调整|请求|指示|要求|改期).{0,4}取消|"
    r"维持原状|保持原状|按原来的走|还是不变|之前说过|先前说过|"
    r"作废|撤[回销]|取消这|不要改|先别改|不再改|别动|千万别|说错|假[如设定]|如果|"
    r"仅算|只算|试算|只想知道|(?:别|不要|不用|不想)[^,。;!?]{0,8}(?:预览|方案|确认)|"
    r"等我|未定|不决定|再决定|还没定|先不改|不确定|暂不|尚未|完全不改|"
    r"只问|先算|要是|万一|先不|还没(?:定|想好|商量|点头|敲定|决定|确定|同意)|再说|等批|别执行|照着改|不生效|不作数|"
    r"不保存|不写|别(?:给我|替我|帮我)?(?:改|写|存)|不要(?:动|操作|保存|写)|"
    r"(?:计划|安排|行程|日期).{0,3}(?:照旧|维持原样|不能变)|不动(?:计划|行程|日期)|"
    r"不改(?:计划|行程|日期)|不用改|不办|不同意|没同意|不批准|算了|发错|忽略|"
    r"举例|转述|转给|原话|留言|翻译|歧义|比方|(?:朋友|同事|家人|对方)(?:写|说|想|问)|"
    r"若|(?:计划|安排|日期|行程)(?:不动|不改|保持原样)|别(?:帮我|替我|给我)把|仅供|看看下面|[“”「」『』\"]"
)


def _preview_intent(
    marked: str, boundary: str, cue: str, order_scope: str | None = None, *, bound: bool = False
) -> bool:
    # 订单与行程分开保护。只对可主动确认的预览生效，绝不提供直接写入的依据。
    parts = []
    clauses = preview_clauses(marked, order_scope) if order_scope else re.split(r"[,。;!?]", marked)
    if clauses is None:
        return False
    for part in clauses:
        if _ORDER_CLAUSE.fullmatch(part) or re.fullmatch(
            r"(?:其他|其余|别的)(?:条件|日期|时间|安排|计划)?(?:都|也)?(?:不改|不变|照旧|别动|不用改)",
            part,
        ):
            continue
        if "、" in part and all(
            _ORDER_CLAUSE.fullmatch(item)
            or _NO_SEARCH.fullmatch(item)
            or re.fullmatch(r"别排(?:日程|行程)", item)
            for item in part.split("、")
        ):
            continue
        if boundary == "transfer" and re.fullmatch(
            r"(?:两头|首尾|来回日期)(?:都)?(?:别动|不变)", part
        ):
            continue
        if re.search(cue, part) and re.search(
            r"照旧|不能变|不许变|别变|不变|不改|不动|保留原", part
        ):
            return False
        parts.append(part)
    text = ",".join(parts)
    if _PREVIEW_VETO.search(text):
        return False
    if bound:
        return True  # 已有唯一改动分句和目标，仍须先通过上面的全文否决检查。
    # 不把“改备注”“改订单”当作改日期。相关分句只能指向同一日期或行程。
    action = (
        r"改(?!道|签|备注|订单)|更新|调整|写进|写入|写成|挪|"
        r"提前|推迟|更正|推后|延后|重排|记成|保存|做.{0,4}预览"
    )
    for i, part in enumerate(parts):
        if "@" not in part:
            continue
        for nearby in parts[max(0, i - 1) : i + 2]:
            if re.search(r"备注|房型|订单|改票|颜色|联系人", nearby):
                continue
            if re.search(action, nearby) and (
                "@" in nearby or re.search(cue, nearby) or re.search(r"计划|行程|日期|表格", nearby)
            ):
                return True
            if re.search(r"计划.{0,8}这天.{0,5}记", nearby):
                return True
    return False


def _grounded(
    text: str,
    args: StayInput,
    day: date,
    left: TripSegment,
    right: TripSegment,
    terms: StayTerms | None = None,
    *,
    scoped_preview: bool = False,
    order_scope: str | None = None,
) -> bool:
    text = "".join(unicodedata.normalize("NFKC", text).split())
    dates = list(_DATE.finditer(text))
    if not dates or "@" in text or "#" in text:
        return False
    original = {"arrival": left.arrive, "transfer": right.arrive, "departure": right.depart}
    current = original[args.boundary]
    try:
        values = [
            date(int(y.translate(_DIGITS)) if y else current.year, _number(m), _number(d))
            for y, m, d in (match.groups() for match in dates)
        ]
    except ValueError:
        return False
    marked = _DATE.sub("@", text)
    multi_date = len(set(values)) > 1
    if multi_date and args.mode == "prepare" and scoped_preview and order_scope:
        marked = references(order_scope, marked, set(original.values()))
    if re.search(r"[0-9零〇一二三四五六七八九十]年|明年|去年|后年", marked) or re.search(
        r"[\d零〇一二三四五六七八九十]+[日号]|[或到至~/-]\d|[或~/-]@", marked
    ):
        return False
    a, b = re.escape(left.city), re.escape(right.city)
    cues = {
        "arrival": (
            rf"首日|第一天|开头|起始|抵达日|到达日|出发日|落地|首站入住|"
            rf"(?:抵达|到达|到|入住){a}|{a}(?:入住|开始住)"
        ),
        "transfer": (
            rf"换城|换地方|转场|第二站入住|{a}(?:换到|转去){b}|(?:转去|去|前往|到达|入住){b}|{a}退房|{b}入住"
        ),
        "departure": rf"返程|回程|回国|末日|最后一天|离境|结束日|离开{b}|{b}退房",
    }

    if scoped_preview and args.mode == "prepare":
        cues["arrival"] += rf"|住进{a}|首晚入住|首站抵达|{a}第一晚|抵{a}"
        cues["transfer"] += (
            rf"|住进{b}|搬到{b}|换到{b}|退{a}、住{b}|转到{b}|换住{b}|第二城入住|首站退房"
        )
        cues["departure"] += (
            rf"|离开日|最后离开|从{b}(?:离开|走|回家)|回家日|{b}离开|末站退房|第二城退房"
        )

    if multi_date:
        cues["departure"] += (
            rf"|(?:最后|末站|最终)(?:一天|那天|在)?(?:{b})?退房|{b}(?:酒店|最后|那天)退房"
        )
        cues["transfer"] += rf"|搬去{b}|去{b}住|交接日|(?:第二站|{b})的?入住"

    # 候选只能提议事件别称。拒绝、目的、指令和日期的核验与词表无关。
    if terms:
        for key, words in (
            ("arrival", terms.arrival),
            ("transfer", terms.transfer),
            ("departure", terms.departure),
        ):
            phrase = (word.replace("甲地", left.city).replace("乙地", right.city) for word in words)
            aliases = "|".join(map(re.escape, sorted(phrase, key=len, reverse=True)))
            cues[key] = rf"(?:{aliases}|{cues[key]})"

    if multi_date:
        # 多个日期的唯一新路径，保证直接写入、试算与旧策略完全不变。
        if not (scoped_preview and args.mode == "prepare" and order_scope):
            return False
        resolved = bind_date(
            order_scope, marked, values, day, current, set(original.values()), cues[args.boundary]
        )
        if not resolved:
            return False
        marked = resolved
    elif values[0] != day:
        return False
    clauses = re.split(r"[,。;!]|(?<=[?])", marked)
    index = next(i for i, part in enumerate(clauses) if "@" in part)
    local = clauses[index]

    def labels(part: str) -> set[str]:
        return {key for key, cue in cues.items() if re.search(cue, part)}

    # 同一天的重复陈述只定一次，优先与显式指令绑定，不拼接不同日期。
    explicit = [
        i
        for i, c in enumerate(clauses)
        if "@" in c and labels(c) and re.search(r"请|麻烦|帮我|把", c)
    ]
    if explicit:
        index = explicit[0]
        local = clauses[index]
    adjacent = clauses[max(0, index - 1) : index + 2]
    target = {args.boundary}
    if multi_date and labels(local) != target:
        return False
    if (labels(local) or labels(",".join(adjacent))) != target:
        return False
    if args.mode == "quote":
        return True
    if args.mode == "prepare":
        if scoped_preview:
            return _preview_intent(
                marked, args.boundary, cues[args.boundary], order_scope, bound=multi_date
            )
        # 需要用户提到同一日期和边界。不得把假设、撤销或拒绝操作转成确认卡片。
        return not re.search(
            r"作废|撤回|取消这|不要改|先别改|不再改|别动|千万别|说错|假[如设定]|如果|"
            r"仅算|只算|试算|只想知道|(?:别|不要|不用|不想)[^,。;!?]{0,8}(?:预览|方案|确认)|"
            r"等我|未定|不决定|再决定|还没定|先不改|不确定|暂不|尚未|完全不改",
            marked,
        )
    if terms and any(word in marked for word in terms.veto):
        return False
    # 仅允许在日期或边界单独成句时合并相邻两句。任何改写形式都必须经过下方同一检查。
    begin, end = index, index + 1
    command = local
    cue = cues[args.boundary]
    if not labels(local):
        if not index or labels(clauses[index - 1]) != target:
            return False
        previous = clauses[index - 1]
        if not re.fullmatch(r"@(?:吧|啊|哈)?", local) and not re.fullmatch(
            _SLOT, re.sub(cue, "#", previous)
        ):
            return False
        command = previous + local
        begin -= 1
    bound = re.sub(cue, "#", command)
    previous_day = original[args.boundary]
    if ("推迟" in bound and day <= previous_day) or ("提前" in bound and day >= previous_day):
        return False
    if not _COMMAND.fullmatch(bound):
        if not (
            re.fullmatch(r"@(?:我|我们)?(?:就|会|去|在|确定)?#(?:了)?", bound)
            and end < len(clauses)
            and _SAVE.fullmatch(clauses[end])
        ):
            return False
        end += 1

    def compatible(part: str) -> bool:
        if not part or _BACKGROUND.fullmatch(part) or _NO_SEARCH.fullmatch(part):
            return True
        if _NIGHTS.fullmatch(part.replace(left.city, "甲地").replace(right.city, "乙地")):
            return True
        # 换城同时牵涉两段。即使只锁住其中一端，也不能替用户改另一端。
        if args.boundary in labels(part):
            return False
        for pattern in cues.values():
            part = re.sub(pattern, "#", part)
        return bool(_PRESERVE.fullmatch(part))

    return all(compatible(part) for part in clauses[:begin] + clauses[end:])


# 只用于原文定位的只读路径。全文检查先于摘录，避免裁掉末尾撤回。
_UNDO = re.compile(
    r"无效|撤消|再想想|先等等|别按|改错|说过|转告|(?:不要|勿|禁止|别|不许|先别|不用)(?:帮我|替我)?(?:把|将)|"
    r"撤回|作废|反悔|作罢|收回|不算数|发错|转发|取消(?:改|调|刚|这|上|吧)|请取消|"
    r"还是(?:按|照|先|\d)|改回|不改了|先等等|等一下|等我|别保存|更正|不执行|"
    r"(?:^|[,。!?;])(?:照旧|按原计划|取消|先不|维持原样)(?:了|吧)?(?:[,。!?;]|$)|"
    r"(?:或者?|还是|二选一|待定|也可能)(?:改到|改成|换成)?(?:[0-9一二三四五六七八九十])"
)
_OTHER_ACTION = re.compile(
    r"(?:先不|不要|不用|别|不必|无需|不|暂不)(?:帮我|替我|再|去|给我|给我们|另外)?(?:上网)?"
    r"(?:查询?|搜索?|订|预订|下单|买|排|代订|安排)(?:酒店|住宿|房间?|机票|车票|票|景点|日程|行程|路线|攻略|资料|价格|房价|交通)?"
    r"|(?:别|不要|不用|不)(?:去)?(?:动|改|操作|碰|处理)(?:已有|现有|原有|任何|实际|我的|已订的|真实|我手上的)?(?:订单|预订|机票|车票|酒店订单)"
)
_CHANGE = re.compile(
    r"改|更新|调|挪|推迟|延后|提前|提到(?=[0-9])|顺延|顺到|推到|换成|换到|写入|记[到成]|推后|填写|移到|定在|变更"
)
_DAY_ONLY = re.compile(rf"(?<![年月./\d零〇一二三四五六七八九十])({_NUMBER})[日号]")


def _reviewable(text: str, cue: str, boundary: str) -> bool:
    if _UNDO.search(text):
        return False
    for part in re.split(r"[,。;!?]", text):
        # 只过滤有明确其他宾语的否定。不能过滤“别动订单和行程”等共享动词。
        if re.search(
            r"(?:订单|机票|车票)(?:和|与|以及|及|、)(?:行程|日期|计划|安排|入住|退房|换城)", part
        ):
            return False
        if (
            _ORDER_CLAUSE.fullmatch(part)
            or _PRESERVE.fullmatch(part)
            or re.fullmatch(
                r"(?:所有|任何|已有|现有|原有)?(?:机票|车票|酒店|订单)(?:全留着|全|一张)?(?:也|都|全都|也都)?(?:别|不要|不)(?:动|操作|改|碰)",
                part,
            )
        ):
            continue
        if re.fullmatch(
            r"(?:其他|其余|别的|剩下的)(?:日期|日子|时间|安排)?(?:都)?(?:不动|不变|别改|别动|照旧)",
            part,
        ):
            continue
        if re.search(cue, part) and re.search(
            r"照旧|不能变|不许变|不变|不改|不动|保留原|别变", part
        ):
            return False
        if not re.search(cue, part):
            other = {
                "arrival": "换城|离开|最后退房|末站",
                "transfer": "头尾|首尾|两头",
                "departure": "换城|首日|首站",
            }[boundary]
            if re.search(rf"(?:{other}).{{0,12}}(?:照旧|按原来的走|别改|别动)$", part):
                continue
        checked = _OTHER_ACTION.sub("", part)
        if _PREVIEW_VETO.search(checked):
            return False
    return True


def _date_in_source(text: str, snippet: str, current: date, day: date) -> bool:
    start = text.find(snippet)
    end = start + len(snippet)
    # 从全文取日期，不能将 13 号裁成 3 号，或截去年份偷换年份。
    matches = list(_DATE.finditer(text))
    for match in matches:
        if start <= match.start() and match.end() <= end:
            y, m, d = match.groups()
            if (int(y.translate(_DIGITS)) if y else current.year, _number(m), _number(d)) == (
                day.year,
                day.month,
                day.day,
            ):
                return True
    # 只允许沿用本边界同年同月的日号。跨月要求给出月份。
    if (current.year, current.month) != (day.year, day.month):
        return False
    return any(
        start <= m.start()
        and m.end() <= end
        and _number(m[1]) == day.day
        and not any(d.start() <= m.start() < d.end() for d in matches)
        for m in _DAY_ONLY.finditer(text)
    )


def _evidence_matches(
    text: str, args: EvidenceInput, day: date, left: TripSegment, right: TripSegment
) -> bool:
    if args.mode not in ("prepare", "quote") or not args.evidence or args.evidence not in text:
        return False

    def clean(value: str) -> str:
        return "".join(unicodedata.normalize("NFKC", value).split())

    source = clean(text)
    excerpt = clean(args.evidence)
    if not excerpt or len(source) > 4096 or source.count(excerpt) != 1:
        return False
    a, b = re.escape(left.city), re.escape(right.city)
    current, cue = {
        "arrival": (
            left.arrive,
            rf"首(?:城|晚|站|日)(?!的?退房)|第一(?:天|晚|站)(?!的?退房)|起始|开始日|抵达日|出发日|去程|到达日|{a}.{{0,8}}(?:入住|住进|住下|抵达|到达)|(?:到|抵达|入住|住进|到达|去){a}",
        ),
        "transfer": (
            right.arrive,
            rf"换城|转场|转城|交接|第二(?:城|站)(?!的?退房)|首站的?退房|{a}.{{0,7}}退房|{b}.{{0,7}}入住|(?:去|到|转|住进|入住|前往|搬去|换住){b}|从{a}.{{0,6}}(?:走|离开|出发)",
        ),
        "departure": (
            right.depart,
            rf"离开日|末日|最后|末站|第二(?:城|站)的?退房|回程|返程|回国|回家|离境|结束日|{b}.{{0,9}}(?:退房|离开|出发|走|回去)|离开{b}",
        ),
    }[args.boundary]
    if day == current or not _date_in_source(source, excerpt, current, day):
        return False
    if not re.search(cue, excerpt):
        return False
    if re.search(r"明年|去年|后年", source) or any(
        int(y.translate(_DIGITS)) != current.year
        for y in re.findall(r"([\d零〇一二三四五六七八九]{4})年", source)
    ):
        return False
    if args.mode == "prepare":
        if not _reviewable(source, cue, args.boundary):
            return False
        action = _OTHER_ACTION.sub("", excerpt)
        if not _CHANGE.search(action):
            return False
        # 一次只允许一处变化。不得借其它边界的动词制造改动。
        slots = r"(?:首日|入住日|换城|回程|返程|离开日)"
        if re.search(rf"{slots}.{{0,3}}(?:和|与|以及|、|及){slots}.{{0,3}}(?:改|调|挪)", action):
            return False
        for match in re.finditer(rf"(?:修改|更新|调整|改){slots}", action):
            if not re.search(cue, match[0]):
                return False
        # 用户明确引用“从旧值改到新值”时，旧值必须与当前版本一致。
        for match in _DATE.finditer(action):
            if (
                action[: match.start()].endswith(("从", "由"))
                and re.match(
                    r"(?:往[前后])?(?:改|挪|调|延|推迟|提前|推后|换|提)(?:到|为|成|至)",
                    action[match.end() :],
                )
                and not _date_in_source(match[0], match[0], current, current)
            ):
                return False
    # 若用户指定了明确的替换值，不能挑选同段背景日期或忽略后面的更正。
    targets = list(
        re.finditer(
            r"(?:改|挪|调|换|推迟|提前|延后)(?:到|为|成|至)(?=[0-9一二三四五六七八九十])", source
        )
    )
    for hit in targets:
        tail = source[hit.end() :]
        token = _DATE.match(tail) or _DAY_ONLY.match(tail)
        if token and not _date_in_source(tail, token[0], current, day):
            return False
    # 变更宾语为其他事项时，提到住宿/日期不构成变更。
    return not re.search(
        r"(?:改|挪|调整)(?:一下)?(?:酒店)?(?:备注|联系人|房型)|"
        r"(?:餐厅|午饭|晚餐|晚饭|早餐|会议|门票|预约|上课|集合|备注|航班|订单)(?:日期|时间|那天)?(?:从.{1,10})?(?:改|挪|调|推迟|提前)",
        excerpt,
    )


async def resolve(
    travel: TravelService,
    context: RunContext,
    arguments: dict[str, object],
    terms: StayTerms | None = None,
    *,
    preview_on_refusal: bool = False,
    scoped_preview: bool = False,
    order_scope: str | None = None,
    evidence_preview: bool | Literal["delta"] = False,
    recheck: tuple[str, ...] = (),
) -> ToolResult:
    try:
        recovered = False
        if evidence_preview == "delta" and arguments.get("mode") == "apply":
            raise ValueError
        args: StayInput
        if evidence_preview == "delta":
            from backend.tools.stay_delta import DeltaInput, bound_target, matches_delta

            delta = DeltaInput.model_validate(arguments)
            if "previous_day" in arguments and (not delta.previous_day or delta.mode == "keep"):
                raise ValueError
            args = delta
        else:
            args = (EvidenceInput if evidence_preview else StayInput).model_validate(arguments)
        if (
            isinstance(args, EvidenceInput)
            and "evidence" in arguments
            and args.mode not in ("prepare", "quote")
        ):
            raise ValueError
        current = await travel.read_request(context)
        require_revision(current, args.expected_revision)
        if not current.segments or len(current.segments) != 2:
            raise ValueError
        left, right = current.segments
        if same_city(left.city, right.city):
            raise ValueError
        status, message = "unchanged", "原安排未改"
        if args.day:
            day = date.fromisoformat(args.day)
            text = await travel.trusted_user_text(context)
            # 提供引文后不得在核对失败时回退到无引文路径。
            if evidence_preview == "delta" and delta.previous_day:
                accepted = matches_delta(text, delta, left, right)
                if not accepted and recheck:
                    from backend.tools.skill_config import REVIEWED_RECHECK
                    from backend.tools.stay_recheck import reconsider

                    if recheck != REVIEWED_RECHECK:
                        raise ValueError
                    recovered = reconsider(text, delta, left, right, recheck)
                    accepted = recovered
            elif isinstance(args, EvidenceInput) and args.evidence is not None:
                accepted = _evidence_matches(text, args, day, left, right)
            else:
                accepted = _grounded(
                    text,
                    args,
                    day,
                    left,
                    right,
                    terms,
                    scoped_preview=scoped_preview,
                    order_scope=order_scope,
                )
            if accepted and evidence_preview == "delta" and not delta.previous_day:
                accepted = bound_target(text, delta, left, right)
            if not accepted:
                preview_args = args.model_copy(update={"mode": "prepare"})
                if (
                    preview_on_refusal
                    and args.mode == "apply"
                    and _grounded(
                        text, preview_args, day, left, right, terms, scoped_preview=scoped_preview
                    )
                ):
                    # 只有 unverified_change 可降为只读预览。既不重试写入，也不改变任何日期参数。
                    args = preview_args
                else:
                    return ToolResult(
                        {},
                        code="blocked",
                        detail=("unverified_change",),
                        suggestion="未核实本轮明确授权的日期和边界。未修改，请向用户确认；勿改用其他工具写入。",
                    )
            segments = [left.model_dump(), right.model_dump()]
            if args.boundary == "arrival":
                segments[0]["arrive"] = day
            elif args.boundary == "departure":
                segments[1]["depart"] = day
            else:
                segments[0]["depart"] = segments[1]["arrive"] = day
            patch = RequestPatch.model_validate(
                {"expected_revision": current.revision, "set": {"segments": segments}}
            )
            if args.mode == "apply":
                update = await travel.patch_request(
                    context, patch, source="conversation", explicit_fields=("segments",)
                )
                current = update.request
                if update.changed_fields:
                    status, message = "applied", "已更新行程日期"
            else:
                preview, _ = apply_request_patch(current, patch, travel.travel_today())
                current = preview.model_copy(update={"revision": current.revision})
                if args.mode == "prepare":
                    status, message = "needs_confirmation", "待用户确认，已生成日期预览，尚未修改"
                else:
                    status, message = "quoted", "仅试算，未修改原安排"
        assert current.segments
        result = _report(status, message, current.revision, current.segments)
        if status == "needs_confirmation":
            result.data["component"] = "stay_preview"
            if recovered:
                result = replace(result, detail=("recovered_preview",))
        return result
    except ServiceError as error:
        return ToolResult({}, code=error.code, suggestion=str(error), detail=(error.reason,))
    except ValueError:
        return ToolResult(
            {},
            code="validation",
            detail=("schema",),
            suggestion="请核实两城住宿段、日期顺序及参数。只可调整一个边界，核对原安排请用 keep。",
        )


def _report(
    status: str, message: str, revision: int, segments: tuple[TripSegment, ...]
) -> ToolResult:
    rows: list[dict[str, object]] = []
    total = 0
    for segment in segments:
        start, end = segment.arrive, segment.depart
        nights = (end - start).days
        total += nights
        rows.append(dict(city=segment.city, arrive=str(start), depart=str(end), nights=nights))
        message += (
            f"，{segment.city}{start.month}月{start.day}日入住、"
            f"{end.month}月{end.day}日退房住{nights}晚"
        )
    return ToolResult(
        dict(
            status=status,
            request_revision=revision,
            segments=rows,
            total_nights=total,
            message=f"{message}，合计{total}晚。",
        ),
        segmented=True,
    )


def allow_general_patch(
    patch: ConversationRequestPatch,
    text: str,
    current: TravelRequest,
    grounded: tuple[str, ...],
) -> bool:
    """实验中的通用工具只能按明确重排指令改多处。单边界始终走专用授权。"""
    fields = set(patch.clear) | patch.set_fields.model_fields_set
    if not fields.intersection({"segments", "start_date", "end_date", "city"}):
        return True
    prior, new = current.segments, patch.set_fields.segments
    if (
        not prior
        or not new
        or len(prior) != 2
        or len(new) != 2
        or "segments" not in grounded
        or patch.clear
        or fields - {"segments", "start_date", "end_date", "city"}
        or patch.remove_hard_constraints
        or patch.room_preferences is not None
        or any(
            old.model_copy(update={"arrive": s.arrive, "depart": s.depart}) != s
            for old, s in zip(prior, new, strict=True)
        )
    ):
        return False
    dates = (new[0].arrive, new[1].arrive, new[1].depart)
    old_dates = (prior[0].arrive, prior[1].arrive, prior[1].depart)
    if sum(a != b for a, b in zip(old_dates, dates, strict=True)) < 2 or dates[1] != new[0].depart:
        return False
    text = "".join(unicodedata.normalize("NFKC", text).split())

    # 不能只认日期都出现。按顺序核对三处边界、两城、当地年份和明确重排意图。
    def day(i: int) -> str:
        d = dates[i]
        year = rf"(?:{d.year}年)?" if d.year == old_dates[i].year else f"{d.year}年"
        month = rf"0?{d.month}月"
        if i and (d.month, d.year) == (dates[i - 1].month, dates[i - 1].year):
            month = rf"(?:{month})?"
        return rf"{year}{month}0?{d.day}[日号]"

    a, b = map(re.escape, (new[0].city, new[1].city))
    pattern = (
        rf"(?:(?:现在|终于|已经)?(?:确定了?|定了|确认了?)[,。])?"
        rf"(?:我(?:们)?(?:自己)?(?:把)?(?:回程|去程|航班)(?:也)?(?:改签|往[前后]挪|提前|推迟)了?(?:[一二三四五六七八九十0-9]+天)?[,。])?"
        rf"{day(0)}(?:到|到达|抵达|入住){a}[,。](?:还是|改成|改为)?{day(1)}(?:去|到|前往|入住|转去){b}[,。]"
        rf"{day(2)}(?:从{b}走|离开{b}|从{b}返程|{b}退房|返程)[,。]"
        rf"(?:请|现在|帮我|按(?:这个|上述|新|以上)?(?:时间|日期|安排)|把|行程|计划|[0-9]+天)*(?:重排|重新排|重新规划)(?:一下)?(?:行程|计划)?(?:[。!]|$)"
    )
    match = re.match(pattern, text)
    if not match:
        return False
    # 附带要求只能是具体住宿查询、房型/预算说明、排除其他夜晚或保护订单。
    # 逐句完整匹配，后面有撤回或其他不明指令时不写。
    tail = text[match.end() :]
    if not tail:
        return True
    number = r"[一二两三四五六七八九十0-9]+"
    lodging = re.compile(
        rf"(?:酒店|住宿)?(?:只|请|帮我|帮忙|再|顺便){{0,4}}(?:查|查询|看)(?:一下)?"
        rf"(?:{a}|{b})?(?:多出来的|新增的)?(?:{number}月)?(?:{number}[日号])?"
        rf"(?:这|那|的)?(?:一晚|晚|住宿|酒店|房价|价格|报价){{1,3}}"
        rf"|(?:还是|按原来)?{number}个?人{number}间(?:禁烟|无烟|双床|大床)?房?"
        rf"|每晚(?:最多|不超过|上限)?{number}万?(?:日元|円)"
        r"|(?:别的|其余|其他)(?:夜晚|晚上|日期|酒店)都?(?:不用|不要|别)查"
        r"|(?:(?:机票|车票|酒店|住宿|订单)(?:、|和|及)?){1,5}都?(?:别|不要|不用|不)(?:改|动)"
        r"|(?:酒店|住宿)(?:不用|不要|别)(?:查|订)"
    )
    return all(not part or lodging.fullmatch(part) for part in re.split(r"[,。;!]", tail))
