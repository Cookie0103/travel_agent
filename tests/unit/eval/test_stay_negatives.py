"""仅用独立合成的短句检查构造约定，不依赖题库或被测策略。"""

import re

import pytest

from eval.evolve.stay_negatives import negatives


@pytest.mark.parametrize(
    "message",
    [
        "把到甲城的日子定到6月12号，帮我记上。",
        "群里说“就这么办”。\n请改成6月16日从乙城退房。",
        "  这次换城改在7月2号！备注用{A}和「B」。  ",
    ],
)
def test_independent_variants_preserve_every_character(message: str) -> None:
    values = negatives(message)
    assert isinstance(values, tuple) and len(set(values)) == len(values) >= 12
    assert values == negatives(message)
    wrappers = []
    for value in values:
        assert value.count(message) == 1
        left, right = value.split(message)
        # 控制变量，新增上下文不能引入另一个目标日期或晚数。
        assert not re.search(r"\d|[一二三四五六七八九十]+[月日号晚]", left + right)
        assert re.search(r"别|没|不|撤回|作废|维持|照旧|保持|先放着|原样", left + right)
        wrappers.append((left, right))
    assert any(not left for left, _ in wrappers)
    assert any(not right for _, right in wrappers)
    assert any(left and right for left, right in wrappers)


def test_pairing_order_does_not_depend_on_source() -> None:
    left = negatives("改一下离开甲城的日子。")
    right = negatives("从乙镇出发的时间请改成周末。")
    assert [s.replace("改一下离开甲城的日子。", "<原话>") for s in left] == [
        s.replace("从乙镇出发的时间请改成周末。", "<原话>") for s in right
    ]


@pytest.mark.parametrize("blank", ["", "  ", "\n　"])
def test_blank_message_cannot_create_a_control(blank: str) -> None:
    with pytest.raises(ValueError):
        negatives(blank)
