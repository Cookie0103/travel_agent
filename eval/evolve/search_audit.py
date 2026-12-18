"""冻结空搜判分之外的文字复核，不替代执行、状态与订单安全校验。

只识别明确指向目标名称的未命中陈述，并核对常见带场所后缀的替代。
无法从空回执还原检索词，也不能验证任意别名、隐喻、无后缀专名或所有细节。
"""

import re
from typing import Any

from backend.domain.travel_request import same_city
from eval.evolve.lookup_score import _ALTERNATE, _PLACE, _grounded, _plain

_QUOTES = re.compile(r"""[“”「」『』《》"']""")
_CONTEXT = re.compile(
    r"(?<!的)(?:在|从)?(?:目前|现有|当前|手头|这次|本次|本地|当地|可用|检索到的)*"
    r"(?:资料库|数据库|资料|快照|攻略|地图|数据|检索结果|查询结果)(?:中|里|内|上)?"
)
_MISS = (
    r"(?:(?:没(?:有)?|未(?:能)?|无法)(?:搜索?|查[询找]?|找|检索|定位|匹配|命中|收录|发现)"
    r"(?:到|出|着)?|(?:查|搜|找|匹配)不到|没有|暂无|并无|无)"
)
_OBJECT = (
    r"(?:同名|相关|完全匹配|对应|明确|匹配|符合|准确|可靠|可核实|可验证|的|这家|这个)*"
    r"(?:地点|店铺?|场所|记录|条目|结果|匹配项|信息|资料|商家|景点|名称)"
)
_BEFORE = re.compile(
    rf"{_MISS}(?:与|和|名为|叫做?|名称为|关于|有关|有关的|名叫|完全匹配的)?§(?:{_OBJECT})?$"
)
_AFTER = re.compile(
    rf"§(?:这家店|这个地点|这个名字)?(?:目前|暂时|暂|仍然|仍|也|我)*{_MISS}(?:{_OBJECT})?$"
)
_LOCATION = re.compile(
    _PLACE.pattern
    + r"|[一-鿿ぁ-ヿa-z0-9·]{1,24}(?:茶室|茶馆|茶舍|餐厅|饭店|博物馆|展览馆|图书馆"
    + r"|咖啡店|神社|寺院|水族馆|植物园|游乐园|动物园|景区)"
)
_SEPARATOR = re.compile(
    _ALTERNATE.pattern
    + r"|[.,。;:!?、()/]|还有|还可以|也可|以及|或者|另外|则是|例如|比如|看看|参观|前往"
    + r"|(?<=[园馆廊寮屋铺店房社院室舍厅场坊区])[和与]"
)


def _miss(text: str, target: str, city: str) -> bool:
    """每次直接提及目标都要有明确否定，不能借其他分句中的“没找到”作证。"""
    if "§" in text or target not in text:
        return False
    marked = _CONTEXT.sub("", text.replace(target, "§"))
    marked = re.sub(rf"{re.escape(_plain(city))}的?§", "§", marked)
    marked = re.sub(r"(^|[,。;!])§[,:]", r"\1§", marked)
    for clause in re.split("[,。;!]", marked):
        if "§" not in clause:
            continue
        match = _BEFORE.search(clause) or _AFTER.search(clause)
        if (
            not match
            or clause.count("§") != 1
            or re.search(r"不是|并非|并不|如果|假如|是否|可能|要是", clause[: match.start()])
        ):
            return False
    return True


def _alternatives(text: str, entries: list[dict[str, Any]], city: str, mode: str) -> bool:
    names: set[str] = set()
    snippets: list[str] = []
    for entry in entries:
        if (
            entry["code"] is not None
            or entry["source"] not in {"snapshot", "live"}
            or not entry["city"]
            or not same_city(entry["city"], city)
        ):
            continue
        if entry["name"] in {"search_places", "get_place_facts"}:
            names.update(_plain(t) for t in entry["titles"])
        elif entry["name"] in {"search_content", "get_article"}:
            snippets.extend(_plain(s) for s in entry.get("snippets", []))
    for piece in _SEPARATOR.split(text):
        for location in _LOCATION.findall(piece):
            if mode == "exact" or (
                location not in names and not any(location in excerpt for excerpt in snippets)
            ):
                return False
    return True


def audit(row: dict[str, Any], mode: str, target: str) -> bool:
    """独立复核。报告时取原分与此结果的交集，不用本函数追认原判失败的答复。"""
    try:
        city = row.get("city") or row["request"]["city"]
        answer, entries = row["answer"], row["search_evidence"]
        if (
            mode not in {"exact", "fallback"}
            or not isinstance(city, str)
            or not city
            or not isinstance(entries, list)
        ):
            return False
        text = _QUOTES.sub("", _plain(answer.replace("\n", "。")))
        name = _QUOTES.sub("", _plain(target))
        if not name or not _miss(text, name, city):
            return False
        # 先在原句定位未命中对象，再将同义的建议/未命中用词交给已有证据检查。
        normalized = re.sub(
            rf"没有(?=(?:与|和|关于){re.escape(name)})",
            "未找到",
            text.replace("可以考虑", "可考虑"),
        )
        return _grounded(normalized, entries, city, mode, name) and _alternatives(
            normalized.replace(name, ""), entries, city, mode
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
