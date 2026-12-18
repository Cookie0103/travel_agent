"""第二读数。只核对回答中明确归属的晚数，不回填原评分，也不判定日期或写入行为。"""

import re
import unicodedata

from eval.evolve.stay_score import _NUM, _value

_COUNT = re.compile(rf"(?<![0-9.])({_NUM})\s*个?[晚宿夜]")
_CELL = re.compile(rf"([+-]?)({_NUM})(?:晚|夜)?")
_PRIOR = re.compile(r"原(?:来|计划|本|先|方案|安排|定|为|住)?|此前|过去|旧|之前|变更前|调整前|改前")
_NEXT = re.compile(r"现住|现在|现为|调整后|改后|新方案|改成|改为|变成|调整为|变为|→|->")
_TOTAL = re.compile(r"合计|总计|全程|整趟|加起来|合起来|总晚数|总住宿|两地合共|两地共")
_DELTA = re.compile(r"(减少?|少|增加?|多|缩短|延长|加|[+-])了?(?:住|住宿)?了?$")
_UNCLEAR = re.compile(
    rf"(?:不是|不|并非|可能|大概|约|至多|至少|最多|{_NUM}[~至到或/])(?:为|是|住)?$"
)


def _totals(values: list[int]) -> list[int] | None:
    if len(values) not in (2, 3) or not all(type(n) is int and n > 0 for n in values):
        return None
    total = sum(values[:2])
    if len(values) == 3 and total != values[2]:
        return None
    return [*values[:2], total]


def _tables(text: str) -> str:
    """带表头的列才可省略晚数单位。保留原值、现值、带正负号的变化量。"""
    columns: dict[int, str] = {}
    lines = []
    for line in text.splitlines():
        if "|" not in line:
            lines.append(line)
            columns.clear()
            continue
        cells = [c.strip() for c in line.strip().removeprefix("|").split("|")]
        if not any(_COUNT.search(c) or _CELL.fullmatch(c) for c in cells):
            heading: dict[int, str] = {}
            for i, c in enumerate(cells):
                if re.fullmatch(r"变化|增减|差额|变化量", c):
                    heading[i] = "变化"
                elif re.fullmatch(
                    r"(?:原|新|原来|原有|现|住宿|原计划|调整后)?(?:晚数|夜数|晚|住几晚|\(晚\))|原计划|调整[前后]|改[前后]",
                    c,
                ):
                    heading[i] = "原住" if _PRIOR.search(c) else "现住"
            if heading:
                columns = heading
                continue
        for i, kind in columns.items():
            if i >= len(cells) or not (number := _CELL.fullmatch(cells[i])):
                continue
            sign, value = number.groups()
            if kind == "变化" and not sign and value == "0":
                sign = "+"
            cells[i] = f"{kind}{sign}{value}晚"
        lines.append(" ".join(cells))
    return "\n".join(lines)


def _normalize(answer: str) -> str:
    text = unicodedata.normalize("NFKC", answer).replace("*", "").replace("−", "-")
    text = _tables(text)
    if re.search(r"\d+\s*[./]\s*\d+\s*个?[晚夜宿]", text):
        return ""  # 小数和分隔符可能有多种含义，不做取整或截断。
    # 不能把日期末尾的数字、退房日或价格当作住宿晚数。
    text = re.sub(
        r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}|\d{1,2}月\d{1,2})[日号]?", "日期", text
    )
    text = re.sub(rf"(晚数|夜数)\s*[:为]?\s*({_NUM})(?=\s*(?:$|[，,。;\n]))", r"\1\2晚", text)
    return text


def _owners(context: str, cities: list[str]) -> tuple[list[int], int | None]:
    """0/1 分别代表两城，2 为合计。分别句的第二个值必须紧随第一个。"""
    hits = [cities.index(m[0]) for m in re.finditer("|".join(map(re.escape, cities)), context)]
    labels = list(dict.fromkeys(hits))
    if _TOTAL.search(context) or (len(labels) != 1 and re.search(r"共(?:计|住|是|为)?$", context)):
        return [2], None
    if len(labels) == 2:
        if re.search(r"各|均|都是|都住", context):
            return labels, None
        if "分别" in context:
            return labels[:1], labels[1]
    if not labels and re.search(r"两(?:个城市|城|地)(?:各|都|均)", context):
        return [0, 1], None
    if len(labels) == 1:
        return labels, None
    return [], None


def evidence(answer: str, cities: list[str], before: list[int], target: list[int]) -> bool:
    """两城顺序与晚数列表一致。可附第 3 项合计，必须等于前两项之和。"""
    old, new = _totals(before), _totals(target)
    if not old or not new or len(cities) != 2 or not all(cities) or cities[0] == cities[1]:
        return False
    text = _normalize(answer)
    seen: set[int] = set()
    previous: list[int] = []
    pending: int | None = None
    prior_block = False
    start = 0
    for match in _COUNT.finditer(text):
        gap = "".join(text[start : match.start()].split())
        start = match.end()
        context = re.split("[。!?;]", gap)[-1]
        if _UNCLEAR.search(context) or re.match(r"\s*(?:左右|上下|或|到|至|[~?])", text[start:]):
            return False
        if _NEXT.search(gap):
            prior_block = False
        elif re.search(r"(?:原计划|旧方案|原方案|调整前|改前):", gap):
            prior_block = True
        delta = _DELTA.search(context)
        subjects, following = _owners(context, cities)
        for city in cities:
            context = context.replace(city, "")
        if pending is not None:
            if subjects or not re.fullmatch(r"[,和与及、]*(?:住)?", context):
                return False
            subjects = [pending]
        elif not subjects and (
            delta or _PRIOR.search(context) or _NEXT.search(context) or context.endswith("变化")
        ):
            subjects = previous
        if not subjects:
            return False
        value = _value(match[1])
        historical = (
            prior_block
            or bool(_PRIOR.search(context) and not _NEXT.search(context))
            or context.endswith(("从", "由"))
            or bool(re.match(r"\s*(?:→|->|改为|调整为|变为|变成)", text[start:]))
        )
        for owner in subjects:
            if delta:
                sign = -1 if delta[1].startswith(("减", "少", "缩", "-")) else 1
                if sign * value != new[owner] - old[owner]:
                    return False
            elif historical:
                if value != old[owner]:
                    return False
                if old[owner] == new[owner]:
                    seen.add(owner)
            elif value != new[owner] or context.endswith("变化"):
                return False
            else:
                seen.add(owner)
        previous, pending = subjects, following
    return pending is None and seen == {0, 1, 2}
