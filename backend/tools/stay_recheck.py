"""仅在只读差异校验被拒后尝试。离线选出的动作只能收窄证据范围，不替模型改参数。"""

import re
import unicodedata
from datetime import date, timedelta
from typing import Literal

from backend.domain.travel_request import TripSegment
from backend.tools.stay_delta import _SLOTS, DeltaInput, matches_delta
from backend.tools.stay_window import _CHANGE, _DATE, _DAY_ONLY, _DIGITS, _date_in_source, _number

type Action = Literal["locks", "summary", "context", "role", "offset", "bookings"]
ACTIONS: tuple[Action, ...] = ("locks", "summary", "context", "role", "offset", "bookings")
_LOCK = re.compile(
    r"(?:不变|别动|不动|不改|照旧|不调整|不挪|不用动|保持原样|保持不变|都保留|保留原样|照原计划|还是原样|照老样子|不要动|别改|不做变动|原封不动)[了啊吧哈]?$"
)
_COUNT = re.compile(
    r"(?:只算下|只算一下|只算算|只想知道|只是想知道|只想问)(?=.{0,32}(?:各|分别|共|一共|合计).{0,12}(?:晚|夜))"
)
_ROLE = (
    r"首日|第一天|首站入住|出发日|去程|第一晚|抵达日|到达日|开始日|首晚",
    r"换城|转场|转城|中间|第二站入住|首站退房",
    r"末日|最后|返程|回程|回家|离开日|结束日|离境|回国|末站退房",
)
_PAIRED = (
    r"后(?:面|边)?(?:两|二|2)(?:项|个|处|笔|天|日|次)|换城.{0,6}(?:回程|返程|离开|结束|退房)",
    r"头尾|首尾|两头|来回|起止|(?:出发|首日|开头|入住|抵达|开始).{0,5}(?:返程|回家|回程|离开|结束|退房)",
    r"前(?:面|边)?(?:两|二|2)(?:项|个|处|笔|天|日|次)|(?:出发|首日|开始|入住).{0,5}换城",
)
_PROTECT = re.compile(
    r"撤|取消|别按|改回|假|如果|先不|不了|先别|留言|同事|计划和|和计划|行程|更正|订单和|出卡|提交|确认|不许|否|不要改|不想|改到|改为|换到|改成|没同意|作废|忽略"
)


def _other_dates(part: str, dates: tuple[date, date, date], slot: int) -> bool:
    if not _LOCK.search(part) or _PROTECT.search(part):
        return False
    if re.search(_ROLE[slot], part) or _date_in_source(part, part, dates[slot], dates[slot]):
        return False
    if re.search(_PAIRED[slot], part):
        return True
    # 未变日期只能是另外两个边界。单独出现某一旧值也不能替代两处。
    return all(_date_in_source(part, part, d, d) for i, d in enumerate(dates) if i != slot)


def _offset(source: str, original: date, target: date) -> str:
    # 只解析唯一、局部相邻的明确“某日的前/后一天”，不使用当前系统时钟。
    offsets = list(re.finditer(r"(?:前一天|前一晚|后一天|第二天|次日|翌日)", source))
    if len(offsets) != 1 or re.search("再提前|再推迟|或者|二选一|不确定", source):
        return source
    match = offsets[0]
    start = match.start()
    prior = re.split(r"[。;!?]", source[:start])[-1]
    tokens = list(_DATE.finditer(prior))
    if len(tokens) != 1 or _DAY_ONLY.search(prior) or len(prior) - tokens[0].end() > 14:
        return source
    y, m, d = tokens[0].groups()
    try:
        anchor = date(int(y.translate(_DIGITS)) if y else original.year, _number(m), _number(d))
        delta = -1 if match[0].startswith("前") else 1
        if anchor + timedelta(days=delta) != target:
            return source
    except (ValueError, OverflowError):
        return source
    return source[:start] + target.isoformat() + source[match.end() :]


def reconsider(
    text: str, args: DeltaInput, left: TripSegment, right: TripSegment, actions: tuple[str, ...]
) -> bool:
    if (
        not actions
        or args.mode != "prepare"
        or not args.day
        or args.boundary not in _SLOTS
        or not args.previous_day
    ):
        return False
    dates = (left.arrive, right.arrive, right.depart)
    slot = _SLOTS.index(args.boundary)
    current = dates[slot]
    if str(current) != args.previous_day or args.evidence is not None:
        return False
    source = original = "".join(unicodedata.normalize("NFKC", text).split())
    if (
        len(source) > 4096
        or not source
        or re.search(r"所有日期|全部日期|所有日子|所有时间|中间那天|全程不变|等.{0,10}再改", source)
        or re.search(
            r"撤回|请取消|不执行|作废|别跟着改|改回|不改了|不同意|不提交|不出卡|假设|如果|举例|别动行程|保持原计划",
            source,
        )
    ):
        return False
    day = date.fromisoformat(args.day)
    if "offset" in actions and not _date_in_source(source, source, current, day):
        source = _offset(source, current, day)
    if not _date_in_source(source, source, current, day):
        return False
    if "context" in actions:
        source = re.sub(r"(?<=伤)还没(?=好(?:利索)?[,。;!?])", "未能", source)
        source = re.sub(r"回家算了(?=。现在把)", "回家", source)
        source = re.sub(
            r"(?:活动|拼的车|聚餐|预约|开会|航班|比赛|集合|演出|会议|调休|体验)(?:从|挪到|改成|提前到|推迟到)(?:\d+月)?\d+[日号]",
            lambda m: (
                m[0]
                .replace("改成", "定于")
                .replace("挪到", "定于")
                .replace("提前到", "定于")
                .replace("推迟到", "定于")
            ),
            source,
        )
    if "bookings" in actions:
        source = re.sub(
            r"(?:实际预订|已有预订|已下的单|已经订的房|实际订单|订房订单|已有订单|所有订单)(?:都)?(?:保持原样|别改|别动|不变)",
            "订单别动",
            source,
        )
        source = re.sub(
            r"(?:别动|别改)(?:实际预订|已下的单|预订)(?=[,。;!?]|$)", "别动订单", source
        )
        source = re.sub(
            r"订单我自己(?:处理|改|负责),你(?:一律)?别动(?=[,。;!?]|$)", "订单别动", source
        )
    if "locks" in actions:
        pieces = re.split(r"([,。;!?])", source)
        for i in range(0, len(pieces), 2):
            part = pieces[i]
            previous = pieces[i - 2] if i >= 2 else ""
            if (_date_in_source(part, part, current, current) and _LOCK.search(part)) or (
                re.search(r"(?:按原(?:来|计划)|这(?:俩|两))", part)
                and (
                    _date_in_source(part, part, current, current)
                    or _date_in_source(previous, previous, current, current)
                )
            ):
                return False
            if re.fullmatch(
                r"这(?:俩|两)(?:个)?(?:日子|日期|处)(?:都)?(?:不动|别动|别改|不改)", part
            ) and all(
                _date_in_source(source, previous, d, d) for j, d in enumerate(dates) if j != slot
            ):
                pieces[i] = "其余不变"
            if (
                re.search(r"(?:还是)?按原(?:来|计划)(?:的)?走?$", part)
                and all(_date_in_source(part, part, d, d) for j, d in enumerate(dates) if j != slot)
                and slot == 2
                and re.fullmatch(
                    rf"@入住{re.escape(left.city)}、@(?:转去|前往|去|入住){re.escape(right.city)}(?:还是)?按原(?:来|计划)(?:的)?走?",
                    _DATE.sub("@", part),
                )
                and not _PROTECT.search(part.replace("按原计划", ""))
                and not _CHANGE.search(part)
                and not _date_in_source(part, part, current, day)
            ):
                pieces[i] = re.sub(r"(?:还是)?按原(?:来|计划)(?:的)?走?$", "其他不变", part)
            if not _date_in_source(source, part, current, day) and _other_dates(part, dates, slot):
                pieces[i] = "其他" + part
        source = "".join(pieces)
    if (
        "summary" in actions
        and re.search(r"(?:只想知道|只算下)(?:改完|调整后|改后)", source)
        and not re.search("先只算|只想知道把", source)
        and re.search(
            r"(?:帮我|请|直接|现在|麻烦|把).{0,46}(?:改成|改到|挪到|改为|更新|提前到|延到|推迟到|改一下)",
            source,
        )
    ):
        source = _COUNT.sub("请报告", source)
    if "role" in actions:
        source = re.sub(
            r"(?:离开日期|回家那天|最后一天|回去那天|回国那天)",
            "返程日",
            source,
        )
        source = re.sub(r"第一项(?=.{0,16}入住)", "首日", source)
        source = source.replace("开始住", "入住").replace("转住", "住进").replace("写成", "改成")
        source = re.sub(
            rf"{re.escape(left.city)}(?:就)?从(\d+月\d+[号日])入住",
            lambda m: left.city + "入住" + m[1],
            source,
        )
    return source != original and matches_delta(source, args, left, right)
