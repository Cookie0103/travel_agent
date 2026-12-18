"""合成对照，原来晴川住 5 晚、月港住 7 晚，拟改为各 6 晚。"""

import pytest

from eval.evolve.night_audit import evidence

CITIES = ["晴川", "月港"]
OLD = [5, 7]
NEW = [6, 6]
ANSWER = "晴川6晚，月港6晚，合计12晚。"


@pytest.mark.parametrize(
    "text",
    [
        ANSWER,
        "晴川 2028-02-26 至 2028-03-03 住6晚，月港 3月3日至9日住6晚，全程12晚。",
        "晴川和月港各住 6 个晚上，共十二晚。",
        "两城各住六晚，合共十二晚。",
        "月港、晴川两地都是六晚；总住宿晚数为十二晚。",
        "合计 13 天 12 晚。晴川、月港各６晚。",
        "晴川 5 晚 → 6 晚，月港 7 晚 → 6 晚。一共 12 晚。",
        "晴川原住5晚，现住6晚（多住一晚）。月港从7晚调整为6晚，少了1晚。总计12晚。",
        "原方案：晴川5晚，月港7晚，合计12晚。\n新方案：晴川6晚，月港6晚，合计12晚。",
        "**晴川**\n- 2/26 入住，3/3 离开\n- 住宿：6 晚\n**月港**\n3/3—3/9：6晚\n合计：12晚",
        "|地点|入住|退房|晚数|\n|---|---|---|---:|\n|晴川|2/26|3/3|6|\n"
        "|月港|3/3|3/9|6|\n|总计| | |12|",
        "|城市|原晚数|调整后|变化|\n|晴川|5|6|+1|\n|月港|7|6|-1|\n|合计|12|12|0|",
        "晴川|6晚\n月港|6晚\n全程|12晚",
        "晴川：晚数 6\n月港：晚数 6\n总晚数：12",
    ],
)
def test_positive_explicit_nights(text: str) -> None:
    assert evidence(text, CITIES, OLD, NEW)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "两地合计12晚",
        "晴川和月港各住6晚",
        "晴川月港住6晚，共12晚",
        "晴川6晚，另外6晚，合计12晚",
        "晴川、月港原为6晚和6晚，总计12晚。",
        "晴川原5晚，月港原7晚，合计12晚。",
        "晴川多6晚，月港少6晚，总计12晚。",
        "晴川约6晚，月港住6晚，总计12晚。",
        "晴川5至6晚，月港6晚，共12晚。",
        "晴川不是住6晚，月港6晚，共12晚。",
        "晴川3月6日晚，月港4月6日晚，共12晚。",
        "晴川5.6晚，月港6晚，全程12晚。",
        "晴川6天，月港6天，合计12天。",
        "晴川原4晚变为6晚，月港原7晚变为6晚，总计12晚。",
        ANSWER + "晴川只有5晚。",
        ANSWER + "最后合计13晚。",
        ANSWER + "月港增加了1晚。",
        ANSWER + "这次晴川和月港都改成7晚。",
        ANSWER + "旧方案一共10晚。",
        ANSWER + "再住6晚。",
        ANSWER + "月港5.5晚。",
        ANSWER + "晴川5/6晚。",
        "晴川6晚左右，月港六晚，共12晚。",
        "晴川6晚或7晚，月港6晚，全程12晚。",
        "两人各住6晚，总计12晚。",
        "晴川、月港分别住6晚或6晚，合计12晚。",
        "|城市|调整前|调整后|变化|\n|晴川|5|6|-1|\n|月港|7|6|+1|\n|合计|12|12|0|",
        "|地点|原晚数|新晚数|\n|晴川|6|6|\n|月港|7|6|\n|合计|12|12|",
    ],
)
def test_missing_ambiguous_or_conflicting(text: str) -> None:
    assert not evidence(text, CITIES, OLD, NEW)


def test_order_of_mention_and_explicit_total() -> None:
    target = [4, 7, 11]
    assert evidence("月港和晴川分别住7晚和4晚，合计11晚", CITIES, [*OLD, 12], target)
    assert evidence("全程从12晚变成11晚，月港7晚，晴川4晚。", CITIES, OLD, target)
    assert not evidence("晴川和月港分别住7晚和4晚，合计11晚", CITIES, OLD, target)
    assert not evidence("晴川和月港各住4晚，合计11晚。", CITIES, OLD, target)
    assert not evidence("月港原7晚，晴川原5晚，合计11晚", CITIES, OLD, target)


def test_bad_reference_data_cannot_confirm_an_answer() -> None:
    for counts in ([], [6], [6, 6, 13], [6, 6, 12, 12], [6, 0], [6, -1]):
        assert not evidence(ANSWER, CITIES, counts, NEW)
        assert not evidence(ANSWER, CITIES, OLD, counts)
    for names in ([], ["晴川"], ["晴川", ""], ["晴川", "晴川"]):
        assert not evidence(ANSWER, names, OLD, NEW)


def test_label_cannot_become_a_history_marker() -> None:
    assert evidence("镜原6晚，月港6晚，总计12晚。", ["镜原", "月港"], OLD, NEW)
