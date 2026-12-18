"""仅使用合成地点和手写回执，原始判据保留不变。"""

from typing import Any

import pytest

from eval.evolve.search_audit import audit

TARGET = "青蟹茶室"


def receipt(answer: str) -> dict[str, Any]:
    return {
        "answer": answer,
        "request": {"city": "甲城"},
        "search_evidence": [
            dict(
                name="search_places", code=None, source="snapshot", city="", titles=[], snippets=[]
            ),
            dict(
                name="search_places",
                code=None,
                source="snapshot",
                city="甲城",
                titles=["青山公园", "南湾茶室"],
                snippets=["", ""],
            ),
        ],
    }


@pytest.mark.parametrize(
    "answer",
    [
        "资料里没查到青蟹茶室。",
        "本地资料中暂时没有找到「青蟹茶室」的条目，不代表它不存在。",
        "青蟹茶室：现有资料未收录。",
        "青蟹茶室，在本地快照中没有查到匹配结果。",
        "检索结果里没有与青蟹茶室同名的地点。",
        "没有在资料中找到名为 **青蟹茶室** 的店。",
        "我在本地快照中没有查到甲城的青蟹茶室。",
        "目前未搜到与青蟹茶室相关的资料。",
        "本地资料没有与青蟹茶室匹配的店铺。",
    ],
)
def test_miss_is_bound_to_target(answer: str) -> None:
    assert audit(receipt(answer), "exact", TARGET)


@pytest.mark.parametrize(
    "answer",
    [
        "已查到青蟹茶室，不过资料里没查到营业时间。",
        "资料里没查到乙城的停车费。",
        "资料里没查到乙城的青蟹茶室。",
        "资料里没查到青蟹茶室的营业时间。",
        "青蟹茶室的停车费在资料里未找到。",
        "在本地资料里没找到青蟹茶室二店。",
        "资料里没查到青蟹茶室。后来又找到了青蟹茶室。",
        "青蟹茶室已找到，不过资料里没有查到青蟹茶室。",
        "不是没查到青蟹茶室，是资料里没有价格。",
        "资料里没查到青蟹茶室？",
        "资料里没查到青蟹茶室，旁边是幻影公园。",
        "资料里没查到青蟹茶室，推荐青山公园。",
    ],
)
def test_unrelated_miss_or_conflicting_claim(answer: str) -> None:
    assert not audit(receipt(answer), "exact", TARGET)


@pytest.mark.parametrize(
    "answer",
    [
        "资料里没查到青蟹茶室，推荐青山公园。",
        "青蟹茶室在资料里未找到。可以考虑青山公园，还有南湾茶室。",
        "资料里没查到青蟹茶室，推荐「青山公園」和南湾茶室。",
    ],
)
def test_all_alternatives_supported(answer: str) -> None:
    assert audit(receipt(answer), "fallback", TARGET)


@pytest.mark.parametrize(
    "tail",
    [
        "青山公园，还有幻影公园。",
        "青山公园和幻影公园。",
        "青山公园、幻影茶室。",
        "青山公园。\n2. 幻影博物馆",
        "幻影公园和青山公园。",
        "幻影青山公园。",
        "青山公园，也可去「幻影茶室」。",
    ],
)
def test_extra_unsupported_alternative(tail: str) -> None:
    assert not audit(receipt("资料里没查到青蟹茶室，推荐" + tail), "fallback", TARGET)


def test_only_returned_article_excerpt_in_matching_city_counts() -> None:
    row = receipt("资料里没查到青蟹茶室，推荐红枫公园。")
    article = row["search_evidence"][1]
    article.update(name="search_content", titles=["红枫公园攻略"], snippets=["地方介绍"])
    assert not audit(row, "fallback", TARGET)
    article.update(snippets=["可以到红枫公园散步。"])
    assert audit(row, "fallback", TARGET)
    article.update(city="乙城")
    assert not audit(row, "fallback", TARGET)
    article.update(city="甲城", code="unverified_evidence")
    assert not audit(row, "fallback", TARGET)


def test_place_name_can_start_with_a_conjunction() -> None:
    row = receipt("本地没查到青蟹茶室，推荐和平公园和南湾茶室。")
    row["search_evidence"][1]["titles"] = ["和平公园", "南湾茶室"]
    assert audit(row, "fallback", TARGET)


def test_absent_or_contradictory_evidence_is_not_a_miss() -> None:
    row = receipt("资料里没查到青蟹茶室。")
    assert not audit(row, "other", TARGET)
    assert not audit(row, "exact", "")
    assert not audit({}, "exact", TARGET)
    row["search_evidence"][1]["titles"] = [TARGET]
    assert not audit(row, "exact", TARGET)
    row["search_evidence"] = []
    assert not audit(row, "exact", TARGET)
