"""explicit_fields 声明的出处核对：新值必须能在本轮可信用户原话里找到常见写法。

模型自填 explicit_fields 会绕过手填保护；这里按字段做保守的文本核对（同记忆提议引用核验的
“引用必须来自本轮用户原话”思路）。核对不过的字段按“未声明”处理，由服务端来源保护生效。
宁可让模型多问一句，也不让攻略/供应商文本诱导改写手填条件；放宽规则见各函数注释。
"""

import calendar
import re
import unicodedata
from collections.abc import Callable
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any

from backend.domain.choices import without_pace
from backend.domain.itinerary_revision import paired_visits
from backend.domain.room_choices import recognized_room_choices
from backend.domain.travel_request import (
    CITY_ALIASES,
    PACE_ALIASES,
    ConversationRequestPatch,
    LodgingBudget,
    Pace,
    TravelRequest,
    TripSegment,
    pace_constraint,
)
from backend.tools.party_recovery import guard_empty_party, omit_ages, supported_child_ages

_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"〇": 0, "两": 2}
_NUM = r"\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+"
# 数字token只能从“数字串起点”开始匹配：否则在长数字串上每个起点都要回溯一遍，退化成二次方。
_N = rf"(?<![\d.零〇一二两三四五六七八九十百千])(?:{_NUM})"


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


def _cn_small(token: str) -> int | None:
    """0-9999的中文数字（含“十五”“两百”）；非法返回None。"""
    if not token:
        return None
    total, current = 0, 0
    for char in token:
        if char in _DIGITS:
            current = _DIGITS[char]
        elif char in "十百千":
            unit = {"十": 10, "百": 100, "千": 1000}[char]
            total, current = total + (current or 1) * unit, 0
        else:
            return None
    return total + current


def _integer(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    return _cn_small(token)


_CURRENCY = re.compile(r"日元|日圆|日幣|円|元|块|yen|jpy|rmb|cny|人民币|美元|usd|dollars?")
_NOT_MONEY_NEXT = frozenset("月日号点时人位间晚天夜岁周年个口:/-小分秒")
_BUDGET_CUE = re.compile(
    r"(?:预算|budget|总价|费用|价格|price|人均|最多|最高|不超过|上限|每晚|一晚|[¥￥$])"
    r"[^\d零〇一二两三四五六七八九十百千]{0,3}$"
)
_AMOUNT_TOKEN = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)(万|千|百|k(?![a-z])|w(?![a-z]))?"
    r"(?:(?<=[万千])(?P<spoken_tail>\d+)([千百十])?)?"
    r"|(?<![\d零〇一二两三四五六七八九十百千])([零〇一二两三四五六七八九十百千]+)(万)?([一二三四五六七八九])?"
)


def _money_context(text: str, start: int, end: int, has_unit: bool) -> bool:
    """金额必须带金额语境：货币词/符号、万千k/w单位，或紧跟“预算/最多…”；
    紧跟月日号点时人位间晚天等的数字是日期/时间/人数/天数片段，不算金额。"""
    if _CURRENCY.match(text, end) or text[max(start - 1, 0) : start] in ("¥", "￥", "$"):
        return True
    if text[end : end + 1] in _NOT_MONEY_NEXT:
        return False
    return has_unit or bool(_BUDGET_CUE.search(text[max(start - 8, 0) : start]))


def _amounts(text: str) -> set[Decimal]:
    """提取千分位、大小单位和口语金额，例如 1万2、2千5、三万五。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    # 去空白前保留主单位与下一组数字之间的边界，避免把另一笔费用或日期并入口语尾数。
    text = "".join(re.sub(r"(?<=[万千])\s+(?=\d)", ",", normalized).split())
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)  # 只去千分位逗号，子句逗号保留
    units = {"万": 10000, "w": 10000, "千": 1000, "k": 1000, "百": 100, "十": 10}
    found: set[Decimal] = set()
    for m in _AMOUNT_TOKEN.finditer(text):
        raw, unit, spoken_tail, tail_unit, cn, wan, tail = m.groups()
        if raw:
            end = m.end()
            # 紧接计数词的数字也可能属于下一个事实。货币后缀优先于计数词。
            if (
                spoken_tail
                and tail_unit is None
                and text[end : end + 1] in _NOT_MONEY_NEXT - frozenset(":/-")
                and not _CURRENCY.match(text, end)
            ):
                end, spoken_tail = m.start("spoken_tail"), None
            if not _money_context(text, m.start(), end, bool(unit)):
                continue
            scale = units.get(unit, 1)
            value = Decimal(raw) * scale
            if spoken_tail:
                width = len(spoken_tail)
                if (
                    "." in raw
                    or width >= len(str(scale))
                    or re.match(r"\.?\d", text[end : end + 2])
                ):
                    continue
                # 无显式单位时，尾数依次占用主单位以下的高位，前置零保留占位意义。
                increment = Decimal(spoken_tail) * (
                    units[tail_unit] if tail_unit else scale // 10**width
                )
                if increment >= scale:
                    continue
                value += increment
            found.add(value)
        elif (small := _cn_small(cn)) is not None and _money_context(
            text, m.start(), m.end(), bool(wan)
        ):
            found.add(Decimal(small * 10000 + _DIGITS.get(tail, 0) * 1000 if wan else small))
    return found


_NEGATION = re.compile(
    r"(?:不要|不去|不想|不用|不是|不到|不在|不住|不考虑|不选|(?<![特分区告辞道惜性差识辨])别"
    r"|除了|除去|避开|排除|不含)[去到在住逛玩看选]{0,2}$"
)
_CLAUSE_BREAK = re.compile(r"[，,。；;！!？?]")


def _affirmed(name: str, text: str) -> bool:
    """name 在文本里至少有一处不在否定/排除语境（“不要去X”“除了X”）里。"""
    start = text.find(name)
    while start >= 0:
        head = _CLAUSE_BREAK.split(text[max(start - 8, 0) : start])[-1]
        if not _NEGATION.search(head):
            return True
        start = text.find(name, start + 1)
    return False


def _city(value: str, text: str) -> bool:
    key = _compact(value).removesuffix("市")
    names = {key} | {alias for alias, canonical in CITY_ALIASES.items() if canonical == key}
    names |= {_compact(canonical) for alias, canonical in CITY_ALIASES.items() if alias == key}
    return any(name and _affirmed(name, text) for name in names)


_DURATION = re.compile(rf"(?<!第)({_N})\s*(天|晚|夜|日游|days?|nights?)")
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_SHIFT = {"下下": 2, "下": 1, "这": 0, "本": 0}
_WEEKLY = re.compile(r"(?<![上每])(下下|下|这|本)?个?(?:周|星期|礼拜)([一二三四五六日天末])")
_MONTH_DAY = re.compile(rf"(下下|下|这|本)个?月({_N})[号日](?:(?:到|至|~|—|–|-)({_N})[号日])?")
_MONTH_EDGE = re.compile(r"(下下|下|这|本)?个?月(底|初)")
_AFTER = re.compile(rf"({_N})个?(天|日|周|星期|礼拜)(?:之?后|以后)")


def _add_months(day: date, months: int) -> tuple[int, int]:
    index = day.year * 12 + day.month - 1 + months
    return index // 12, index % 12 + 1


def _relative_dates(text: str, today: date) -> set[date]:
    """相对说法推出的小窗口；无法解析的说法（“下个礼拜”“过段时间”）不产生任何日期。"""
    found: set[date] = set()
    days = timedelta
    monday = today - days(today.weekday())
    for word in ("今天", "今晚", "今早", "today"):
        if word in text:
            found.add(today)
    for word in ("明天", "明晚", "明早", "tomorrow"):
        if word in text:
            found.add(today + days(1))
    if re.search(r"(?<!大)后天", text):
        found.add(today + days(2))
    if "大后天" in text:
        found.add(today + days(3))
    for m in _WEEKLY.finditer(text):
        prefix, name = m.groups()
        base = monday + days(7 * _SHIFT[prefix]) if prefix else None
        if name == "末":
            if base:
                found |= {base + days(5), base + days(6)}
            else:
                found |= {today + days(i) for i in range(7) if (today + days(i)).weekday() >= 5}
        elif base:
            found.add(base + days(_WEEKDAY[name]))
        else:
            found.add(today + days((_WEEKDAY[name] - today.weekday()) % 7))
    if "weekend" in text:
        found |= {today + days(i) for i in range(7) if (today + days(i)).weekday() >= 5}
    for m in _MONTH_DAY.finditer(text):
        year, month = _add_months(today, _SHIFT[m.group(1)])
        for token in m.groups()[1:]:
            if token and len(token) <= 4 and (n := _integer(token)):
                if 1 <= n <= calendar.monthrange(year, month)[1]:
                    found.add(date(year, month, n))
    for m in _MONTH_EDGE.finditer(text):
        prefix, edge = m.groups()
        shifts = [_SHIFT[prefix]] if prefix else [0, 1] if edge == "初" else [0]
        for shift in shifts:
            year, month = _add_months(today, shift)
            last = calendar.monthrange(year, month)[1]
            window = range(last - 4, last + 1) if edge == "底" else range(1, 6)
            found |= {d for n in window if (d := date(year, month, n)) >= today or prefix}
    for m in _AFTER.finditer(_MONTH_DAY.sub(" ", text)):
        if len(m[1]) <= 4 and (n := _integer(m[1])) is not None:
            found.add(today + days(n * (1 if m.group(2) in "天日" else 7)))
    return found


# 先消费完整日期和同一范围的右端，再匹配单独日号。显式年/月不得被后缀覆盖。
_CALENDAR = re.compile(
    r"(?<!\d)(?:(?P<year>\d{4}[-/.年]|明年|今年|后年))?"
    r"(?P<month>\d{1,2})[月/.\-](?P<day>\d{1,2})(?!\d)[日号]?"
    r"(?:(?:到|至|~|—|–|-)(?:(?P<last_year>\d{4}[-/.年]|明年|今年|后年))?"
    r"(?:(?P<last_month>\d{1,2})[月/.\-])?(?P<last_day>\d{1,2})(?![\d天晚夜:点时人位间])[日号]?)?"
)


def _year(word: str | None, today: date) -> int | None:
    if not word:
        return None
    if word[0].isdigit():
        return int(word[:-1])
    return today.year + {"今年": 0, "明年": 1, "后年": 2}[word]


def _calendar_days(m: re.Match[str], today: date) -> list[tuple[int | None, int, int]]:
    y = _year(m["year"], today)
    month = int(m["month"])
    result = [(y, month, int(m["day"]))]
    if m["last_day"]:
        finish = int(m["last_month"] or month)
        last = _year(m["last_year"], today)
        if last is None and y is not None:
            last = y + int(finish < month)
        result.append((last, finish, int(m["last_day"])))
    return result


def conflicting_range(patch: ConversationRequestPatch, text: str, today: date) -> bool:
    """仅核对成对写入与唯一、完整、明确年份的区间。不同的候选日期不擅自替用户选。"""
    fields = patch.set_fields
    if not fields.start_date or not fields.end_date or fields.segments:
        return False
    compact = _compact(text)
    matches = list(_CALENDAR.finditer(compact))
    if len(matches) != 1 or not matches[0]["last_day"] or not matches[0]["year"]:
        return False
    rest = _CALENDAR.sub(" ", compact)
    # 不把调整前的区间、排除项或活动日期当成唯一目标。这里只放弃拦截，不授权写入。
    if re.search(
        r"改|换|原|另|或|调整|上次|提早|提前|推迟|延后|延住|顺延|挪|[前后]移|"
        rf"[早晚]{_N}[天晚]|[多少加减](?:住|待|玩)|不去|避开|取消|航班|备选|[0-9][号日]",
        rest,
    ) or _relative_dates(rest, today):
        return False
    return any(
        (v.year, v.month, v.day) != parts
        for v, parts in zip(
            (fields.start_date, fields.end_date), _calendar_days(matches[0], today), strict=True
        )
    )


def _date(
    value: date, text: str, today: date, *, derived: bool = False, known_start: date | None = None
) -> bool:
    """省略的年可以不作约束，已经给出的年份、月份和范围上下文必须共同成立。"""
    dates = [parts for match in _CALENDAR.finditer(text) for parts in _calendar_days(match, today)]
    if any(
        (y is None or value.year == y) and (value.month, value.day) == (m, d) for y, m, d in dates
    ):
        return True
    # 先消费完整日期，避免把“11月17日后”中的 17 日又解析成相对偏移。
    rest = _CALENDAR.sub(" ", text)
    remaining = _MONTH_DAY.sub(" ", rest)
    if re.search(rf"(?<![\d月])0?{value.day}[日号]", remaining):
        return True
    relative = _relative_dates(rest, today)
    if value in relative:
        return True
    if not derived or len(dates) + len(relative) > 1:
        return False
    # “三天后”是出发日偏移，“第一天”是序数，都不能代替住宿时长。
    if dates or relative:
        span = _DURATION.search(_AFTER.sub(" ", remaining))
    else:
        # 只有单独回答总时长，才能从不变的既有出发日推算。不能把“多住两晚”当总晚数。
        if not known_start:
            return False
        span = re.fullmatch(
            rf"(?:那|这次|想|就|共|一共|打算|计划|改成){{0,3}}(?:玩|住|待|停留)?{_DURATION.pattern}吧?[。!]?",
            text,
        )
    count = _integer(span[1]) if span and len(span[1]) <= 4 else None
    if not span or not count or count > 31:
        return False
    delta = count if span[2] in ("晚", "夜", "night", "nights") else count - 1
    if value.toordinal() <= delta:
        return False
    anchor = value - timedelta(days=delta)
    if relative:
        return anchor in relative
    if not dates:
        return anchor == known_start
    y, m, d = dates[0]
    return (y is None or y == anchor.year) and (anchor.month, anchor.day) == (m, d)


def _people(value: int, text: str) -> bool:
    counts = {
        n
        for token in re.findall(
            rf"({_N})\s*(?:个|位|名)?\s*(?:成人|大人|人(?!均|民|气|次|群|家)|口|adults?|people|persons?|pax)",
            text,
        )
        + re.findall(rf"(?:人数|成人数?|adults?)[^\d零〇一二两三四五六七八九十]{{0,4}}({_N})", text)
        if (n := _integer(token)) is not None
    }
    counts |= {
        int(n) for n in re.findall(r"(?<![\d.])(\d+)大(?=人|[\d一二两三]*[小童孩]|$|[,.;!])", text)
    }
    if re.search(
        r"情侣|夫妻|夫妇|两口子|我俩|俩人|老婆|老公|妻子|丈夫|爱人|女朋友|男朋友|对象", text
    ):
        counts.add(2)
    if re.search(r"一个人|独自|单人|solo|自己去|alone", text):
        counts.add(1)
    return value in counts


def _rooms(value: int, text: str) -> bool:
    return value in {
        n
        for token in re.findall(rf"({_N})\s*(?:间|个|個)?\s*(?:房|rooms?)", text)
        + re.findall(rf"(?:房间数?|间数|rooms?)[^\d零〇一二两三四五六七八九十]{{0,4}}({_N})", text)
        if (n := _integer(token)) is not None
    }


def _amount_ok(value: Decimal | None, text: str) -> bool:
    return value is None or value in _amounts(text)


def _lodging_budget(value: LodgingBudget, text: str) -> bool:
    return _amount_ok(value.amount.lower, text) and _amount_ok(value.amount.upper, text)


def _departure(value: time, text: str) -> bool:
    hours = {
        n
        for token in re.findall(rf"({_N})\s*[点時时:]", text)
        if (n := _integer(token)) is not None
    }
    return value.hour in hours or (value.hour >= 12 and value.hour - 12 in hours)


_TRANSPORT = {
    "walk": r"步行|走路|徒步|walk",
    "transit": r"公交|地铁|电车|公共交通|铁路|巴士|transit|train|bus|subway|jr",
    "taxi": r"打车|出租|的士|包车|taxi|uber",
}
_ROOM_CUE = re.compile(
    r"住|房|床|烟|宿舍|舱|青旅|无要求|没要求|没有要求|不挑|随便|都行|都可以|无所谓|不限"
    r"|twin|double|smok|room|bed|dorm|capsule|private|any|nopreference"
)


_PACE_CLAUSE = re.compile(
    r"(?:但(?:是)?|不过)?(?:请|帮我|给我)?(?:我们?)?(?:只|就|仅限?)?"
    r"(?P<scope>这一次|这次|本次|这趟|此次|这回|这次旅行|全程|这天|当天)?"
    r"(?:我(?:们)?)?(?:想要?|要|请|就)?(?:(?:旅行)?节奏)?(?:按|用|选|改成|改为|换成|:|是|为)?"
    rf"(?P<pace>{'|'.join(map(re.escape, PACE_ALIASES))})"
    r"(?:的?节奏|式|一点|点)?(?:来|排|安排|来排|走)?"
    r"(?:地?(?P<density>多|少)(?:跑|逛|去|走|玩|看|打卡)(?:几|一)个?(?:景点|点|站|地方))?吧?"
)
_PACE_UNCERTAIN = re.compile(
    r"""[?"'“”‘’「」『』]|如果|假如|要是|否则|万一|提议|建议|说|听|攻略|朋友想|同事想"""
    r"|不确定|还没定|先别|还是(?:按|用)?(?:特种兵|慢节奏|标准节奏)"
)
_PARTIAL_DAY = re.compile(
    r"(?:第|最后|前|后|头|最初|这|那)[一二两三四五六七八九十几\d]+[天日]"
    r"|(?:明后?|大?后|今|那|这|当)天|[首末今明当]日|(?:周|星期|礼拜)[一二三四五六日天末]"
)
# 单个日期作为独立限定语，区别于“3 月 8 日到 12 日”这类全程起止。
_DAY_ONLY = re.compile(
    rf"(?:只|仅|就)?(?:限于?|在)?(?:{_PARTIAL_DAY.pattern}|(?:\d{{1,2}}月)?\d{{1,2}}[日号]"
    r"|\d{1,2}[/-]\d{1,2})(?:上午|下午|晚上)?"
)


def _pace_clause(clause: str) -> Pace | None:
    # “标准”“正常”“轻松”也可能指房间、交通等，单独出现不能推断节奏。
    match = _PACE_CLAUSE.fullmatch(clause)
    if not match:
        return None
    # 只接受与明确节奏同向的补充说明。“多跑几个点”单独出现不推断节奏。
    if density := match["density"]:
        implied = "特种兵" if density == "多" else "慢节奏"
        if PACE_ALIASES[match["pace"]] != implied:
            return None
    if "节奏" in clause or "特种兵" in clause or clause.endswith(("排", "安排")):
        return PACE_ALIASES[match["pace"]]
    if match["scope"] and match["pace"] == "轻松" and clause.endswith("点"):
        return "慢节奏"
    return None


def _turn_pace(
    text: str, patch: ConversationRequestPatch, current: TravelRequest | None
) -> Pace | None:
    """只补独立、肯定、无歧义的本次指令，日级要求不能放大到多日行程。"""
    if re.search(r"算了|撤回|还是别改|先不改|取消刚才", text):
        return None
    fields = patch.set_fields
    start = fields.start_date or (current.start_date if current else None)
    end = fields.end_date or (current.end_date if current else None)
    single = (
        start is not None
        and start == end
        and not fields.segments
        and not (
            current
            and current.start_date
            and current.end_date
            and current.start_date != current.end_date
        )
        and not ({"start_date", "end_date"} & set(patch.clear))
    )
    # 引文中可能有独立句号，先整体遮住再分句，避免把内部句子当成指令。
    text = re.sub(r"""["'“‘「『][^"'“”‘’「」『』]*["'”’」』]""", "…", text)
    found: set[Pace] = set()
    for sentence in re.split(r"[。!;]", text):
        if _PACE_UNCERTAIN.search(sentence):
            continue
        for clause in re.split(r"[,、]", sentence):
            # 限定也可能后置，例如“按特种兵排，只限最后两天”。
            if not single and _DAY_ONLY.fullmatch(clause):
                return None
            if clause in ("以后", "今后", "下次", "平时") or (
                not single and _PARTIAL_DAY.search(clause)
            ):
                break
            if pace := _pace_clause(clause):
                found.add(pace)
    return next(iter(found)) if len(found) == 1 else None


def reconcile_visits(
    patch: ConversationRequestPatch, text: str, current: TravelRequest
) -> ConversationRequestPatch:
    """用户逐时段规定数量时保留原句。合并走现有硬条件及字段授权，不推断地点。"""
    key = "hard_constraints"
    incoming = patch.set_fields.hard_constraints
    if key in patch.clear or ("景点" not in text and not any(paired_visits(p) for p in incoming)):
        return patch
    existing = current.hard_constraints
    clauses = [p.strip() for p in re.split("[。，；！,;!]", text)]
    stated = tuple(dict.fromkeys(p for p in clauses if paired_visits(p)))
    if re.search(
        r"如果|假如|假设|[?？“”「」『』]|能否|是否|比如|例如|建议|[说问]|不要|不用|取消"
        r"|先别|别改|不改|暂不|无需|只看|只查|仅看|预览|等我|撤回|算了",
        text,
    ):
        stated = ()
    kept = tuple(p for p in incoming if not paired_visits(p) or p in stated or p in existing)
    added = tuple(p for p in stated if p not in (*existing, *kept))
    if (
        patch.remove_hard_constraints
        or len(kept) + len(added) > 20
        or len(set((*existing, *kept, *added))) > 20
    ):
        added = ()
    authorize = (
        not patch.remove_hard_constraints
        and bool(set((*kept, *added)) - set(existing))
        and (set(kept) - set(existing)).issubset(stated)
        and key not in patch.explicit_fields
        and len(patch.explicit_fields) < 15
    )
    if not authorize and not added and kept == incoming:
        return patch
    # 不可把房型等旧值重新写回补丁。服务层会按字段组合并未提及的硬条件。
    fields = patch.set_fields.model_dump(exclude_unset=True)
    explicit = patch.explicit_fields
    if not kept and not added and not patch.remove_hard_constraints:
        fields.pop(key, None)
        explicit = tuple(k for k in explicit if k != key)
    else:
        fields[key] = (*kept, *added)
        if authorize:
            explicit = (*explicit, key)
    return ConversationRequestPatch.model_validate(
        {
            **patch.model_dump(by_alias=True, exclude_unset=True),
            "set": fields,
            "explicit_fields": explicit,
        }
    )


def reconcile_pace(
    patch: ConversationRequestPatch, user_text: str, current: TravelRequest
) -> ConversationRequestPatch:
    """在原有来源校验和合并之前修正本次节奏。只修改请求，不写偏好记忆。"""
    text = _compact(user_text)
    pace = _turn_pace(text, patch, current)
    hard, soft = "hard_constraints", "soft_constraints"
    # 无手填来源时，服务也会接受非 explicit 的字段。必须检查模型实际提交的值。
    if not pace and not {hard, soft}.intersection(patch.set_fields.model_fields_set):
        return patch
    fields = patch.set_fields.model_dump(exclude_unset=True)
    explicit = list(patch.explicit_fields)
    removed = list(patch.remove_hard_constraints)
    old_hard = [v for v in current.hard_constraints if pace_constraint(v)]
    new_hard = any(pace_constraint(v) for v in patch.set_fields.hard_constraints)
    new_soft = any(pace_constraint(v) for v in patch.set_fields.soft_constraints)
    # 服务会按字段独立跳过未授权修改。只有两边都明确且仅做节奏迁移时才能移到软条件。
    transfer = (
        new_soft
        and soft in explicit
        and set(old_hard) <= set(removed)
        and without_pace(patch.set_fields.soft_constraints)
        == without_pace(current.soft_constraints)
    )
    use_hard = new_hard or (old_hard and not transfer) or soft in patch.clear
    target = hard if use_hard and hard not in patch.clear else soft
    if not pace:
        # 否定、转述、选择题或局部要求不能被模型截成全程节奏。
        removed = [v for v in removed if not pace_constraint(v)]
    for name in (hard, soft):
        if name in patch.clear or (not pace and name not in fields):
            continue
        prior: tuple[str, ...] = getattr(current, name)
        incoming = fields.get(name, prior)
        previous = tuple(v for v in prior if pace_constraint(v))
        if not pace and tuple(v for v in incoming if pace_constraint(v)) == previous:
            continue  # 未改节奏的正常更新（包括删除其他软条件）原样保留。
        body = without_pace(incoming)
        if pace:
            # 模型可能照抄整句，不将同一指令再存为一项未核验的自由文本。
            body = tuple(v for v in body if v in prior or _pace_clause(_compact(v)) != pace)
        if not (previous or len(body) < len(incoming) or (pace and name == target)):
            continue
        # 补录节奏不能为其他新增或删除项提升来源权限，已有手填项继续走原守卫。
        unchanged = set(body) <= set(prior) and not (name == hard and set(removed) - set(previous))
        if not pace:
            values = (*body, *previous)
            if unchanged or len(values) > 20:
                # 被拒绝的节奏不应留下空列表写入或把来源改成 conversation。
                fields.pop(name)
                if name == hard:
                    removed.clear()
                explicit = [field for field in explicit if field != name]
                continue
        else:
            if unchanged:
                body = without_pace(prior)
            values = (*body, f"节奏：{pace}") if name == target else body
            if len(values) > 20:
                return patch
        fields[name] = values
        if pace and unchanged and name not in explicit:
            explicit.append(name)
        if pace and name == hard and hard in explicit:
            removed.extend(v for v in previous if v not in values and v not in removed)
    if len(explicit) > 15 or len(removed) > 20:
        return patch
    return ConversationRequestPatch.model_validate(
        {
            **patch.model_dump(by_alias=True, exclude_unset=True),
            "set": fields,
            "explicit_fields": explicit,
            "remove_hard_constraints": removed,
        }
    )


def _free_text(values: tuple[str, ...], text: str, existing: tuple[str, ...] = ()) -> bool:
    """自由文本无法精确核对：模型会把已有条目一并回传，所以只核对新增条目——每项与用户原话至少
    共享一个两字(ASCII三字)片段；房型规范值（如“住宿：无要求”）来自服务端词表，用户谈及
    房型/住宿即可。没有新增条目（纯删除/重排）时只要求用户确有原话。"""
    for item in (value for value in values if value not in existing):
        if recognized_room_choices((item,)):
            if not _ROOM_CUE.search(text):
                return False
            continue
        body = _compact(re.split(r"[：:]", item, maxsplit=1)[-1])
        width = 3 if body.isascii() else 2
        windows = {body[i : i + width] for i in range(max(len(body) - width + 1, 1))}
        if not any(window and window in text for window in windows):
            return False
    return True


def _segments(value: tuple[TripSegment, ...], text: str, today: date) -> bool:
    return all(
        _city(segment.city, text)
        and _date(segment.arrive, text, today)
        and _date(segment.depart, text, today, derived=True)
        for segment in value
    )


# 字段 -> (新值, 用户原话, 今天) 的核对。金额检查自行规范化原话以保留数字边界。
_CHECKS: dict[str, Callable[[Any, str, date], bool]] = {
    "city": lambda value, text, today: _city(value, text),
    "hotel_search_location": lambda value, text, today: _city(value, text),
    "start_date": lambda value, text, today: _date(value, text, today),
    "adults": lambda value, text, today: _people(value, text),
    "rooms": lambda value, text, today: _rooms(value, text),
    "budget": lambda value, text, today: _amount_ok(value, text),
    "lodging_budget": lambda value, text, today: _lodging_budget(value, text),
    "lodging_budget_unlimited": lambda value, text, today: (
        not value
        or bool(re.search(r"不限|无上限|不设上限|没有上限|不在乎|多少都|unlimited|nolimit", text))
    ),
    "transport": lambda value, text, today: bool(re.search(_TRANSPORT[value], text)),
    "departure_time": lambda value, text, today: _departure(value, text),
    "segments": _segments,
}
_FREE_TEXT = ("interests", "hard_constraints", "soft_constraints")


_CLEAR_CUE = re.compile(
    r"清除|清空|删掉|删除|取消|重置|不确定|还没定|没定|先不定|不限|随意|都行|不设|去掉|重来|重新"
)
_CLEAR_ALL = re.compile(r"所有|全部|条件|一切")
_FIELD_WORDS: dict[str, tuple[str, ...]] = {
    "city": ("城市", "目的地", "地点", "city", "去哪", "地方"),
    "hotel_search_location": ("住宿地", "酒店", "位置", "区域", "地点", "附近", "地区", "城市"),
    "start_date": ("日期", "出发", "时间", "几号", "date", "行程", "哪天"),
    "end_date": ("日期", "回", "返", "结束", "离开", "时间", "行程", "date"),
    "adults": ("人数", "人", "成人", "大人", "几个"),
    "rooms": ("房间", "房", "间数", "几间"),
    "budget": ("预算", "budget", "花费", "费用", "价格"),
    "lodging_budget": ("预算", "住宿", "房价", "酒店", "budget", "价格"),
    "lodging_budget_unlimited": ("预算", "住宿", "上限"),
    "transport": ("交通", "出行", "怎么去", "方式"),
    "departure_time": ("出发", "时间", "几点", "时刻"),
    "segments": ("行程", "城市", "日程", "多城", "路线", "日期"),
    "interests": ("兴趣", "偏好", "喜欢"),
    "hard_constraints": ("限制", "要求", "约束", "条件"),
    "soft_constraints": ("偏好", "要求", "条件"),
}


def _clear_cued(name: str, text: str) -> bool:
    """清除某字段需要原话里有清除/不确定/不限线索，且线索附近提到该字段（或“所有/全部/条件”）。"""
    if name == "child_ages":
        # 不能以相邻分句“预算不限”授权清除年龄，也不能忽略“不要清除”中的否定。
        if re.search(r"不要|别|不许|不用|照旧|不变|保留|先不|如果|假如|[?]", text):
            return False
        subject = r"(?:孩子|儿童|小孩|宝宝|小朋友)的?年龄"
        verb = r"(?:清除|清空|重置|删除|删掉|去掉)"
        return any(
            re.fullmatch(
                rf"(?:请|麻烦)?(?:帮我)?(?:先)?(?:{verb}(?:{subject}|(?:所有|全部)条件)|(?:把)?{subject}(?:先)?{verb})",
                clause,
            )
            for clause in re.split(r"[,。;!]", text)
        )
    words = _FIELD_WORDS.get(name, ())
    for cue in _CLEAR_CUE.finditer(text):
        near = text[max(cue.start() - 10, 0) : cue.end() + 10]
        if _CLEAR_ALL.search(near) or any(word in near for word in words):
            return True
    return False


def _display_audience(text: str, adults: int) -> str:
    """只分离独立的展示委托；前文仍交原规则核实同行与否定范围。"""
    compact = _compact(text)
    prefix, _, last = compact.rstrip("。!").rpartition("。")
    if not prefix or not re.fullmatch(
        r"(?:麻烦|请|就)?(?:按这个|按以上要求)?(?:排|安排|规划|把行程)给[他她]们看", last
    ):
        return text
    count = 0
    for part in re.split(r"[,、。!]", prefix):
        party = re.fullmatch(
            rf"({_N})(?:位|名|个)?(?:大人|成人)(?:没有|不带|无)(?:儿童|小朋友|小孩|孩子)", part
        )
        if party and _integer(party[1]) == adults:
            count += 1
        elif not (
            re.fullmatch(r"(?:[0-9]{4}年)?[0-9]{1,2}月[0-9]{1,2}[日号]", part)
            or re.fullmatch(r"[\u4e00-\u9fff]{2,10}必须去", part)
            or _pace_clause(part)
            or any(re.fullmatch(mode, part) for mode in _TRANSPORT.values())
        ):
            return text
    return prefix if count == 1 else text


def guard_child_ages(
    patch: ConversationRequestPatch,
    text: str,
    current: TravelRequest,
    *,
    partial_group: bool,
    separate_audience: bool = False,
) -> ConversationRequestPatch:
    """会话来源也必须核对年龄依据，不能仅依靠手填字段的显式声明保护。"""
    if "child_ages" in patch.clear and current.child_ages is not None:
        return patch if _clear_cued("child_ages", _compact(text)) else omit_ages(patch)
    ages = patch.set_fields.child_ages
    if ages and ages != current.child_ages:
        if not supported_child_ages(ages, text, previous=current.child_ages):
            return omit_ages(patch)
    if (
        separate_audience is True
        and ages == ()
        and current.child_ages is None
        and not partial_group
        and patch.set_fields.adults
    ):
        text = _display_audience(text, patch.set_fields.adults)
    return guard_empty_party(patch, text, current, partial_group=partial_group)


def grounded_fields(
    patch: ConversationRequestPatch,
    declared: tuple[str, ...],
    user_text: str,
    current: TravelRequest | None = None,
    *,
    today: date,
) -> tuple[str, ...]:
    """declared 中新值在 user_text 有出处的字段；clear 需要原话里有清除线索（见 _clear_cued）。
    相对日期按注入的 today 解析。未登记的字段（如 currency/timezone）不接受声明。"""
    text = _compact(user_text)
    keep: list[str] = []
    for name in declared:
        if not text:
            continue
        if name in patch.clear:
            if _clear_cued(name, text):
                keep.append(name)
        elif name in _FREE_TEXT:
            existing = getattr(current, name) if current else ()
            values = getattr(patch.set_fields, name)
            if name != "interests":
                # 有限枚举按用户指令核对，不能凭“不要特种兵”中的两个字授权。
                pace = _turn_pace(text, patch, current)
                if any(
                    v not in existing and pace_constraint(v) not in (None, pace) for v in values
                ):
                    continue
                values = without_pace(values)
            if _free_text(values, text, existing):
                keep.append(name)
        elif name == "end_date" and patch.set_fields.end_date:
            start = current.start_date if current else None
            if "start_date" in patch.clear or patch.set_fields.start_date not in (None, start):
                start = None
            if _date(patch.set_fields.end_date, text, today, derived=True, known_start=start):
                keep.append(name)
        elif name == "child_ages":
            ages = patch.set_fields.child_ages
            if ages is not None and supported_child_ages(
                ages, user_text, previous=current.child_ages if current else None
            ):
                keep.append(name)
        elif name in _CHECKS:
            source = user_text if name in {"budget", "lodging_budget"} else text
            if _CHECKS[name](getattr(patch.set_fields, name), source, today):
                keep.append(name)
    return tuple(keep)
