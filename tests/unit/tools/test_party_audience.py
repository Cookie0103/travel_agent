"""展示对象不是同行者的声明，且不得据此覆盖已有年龄。"""

import pytest

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.grounding import guard_child_ages


def allowed(text: str, known: tuple[int, ...] | None = None, partial: bool = False) -> bool:
    request = TravelRequest(city="东京", child_ages=known)
    patch = ConversationRequestPatch.model_validate(
        dict(expected_revision=0, set=dict(adults=3, child_ages=[]))
    )
    return (
        guard_child_ages(
            patch, text, request, partial_group=partial, separate_audience=True
        ).set_fields.child_ages
        == ()
    )


@pytest.mark.parametrize(
    "ending", ["就按这个排给他们看。", "请把行程给她们看。", "麻烦安排给他们看！"]
)
def test_presentation_audience_alone_does_not_cancel_a_party_declaration(ending: str) -> None:
    text = "11月26日，三位成人没有小朋友，公园必须去，慢节奏。" + ending
    assert allowed(text)
    assert not allowed(text, (9,))
    assert not allowed(text, partial=True)


@pytest.mark.parametrize(
    "other",
    [
        "他们说三位成人没有孩子",
        "第一间房，三位成人没有孩子",
        "三位成人没有孩子，另有婴儿",
        "三位成人没有孩子，带一个7岁女孩",
        "三位成人没有孩子，前面作废",
        "三位成人没有孩子，转述给你",
        "三位成人没有孩子，孩子改为同行",
        "三位成人没有孩子，另外有幼儿",
        "三位成人没有孩子，另有一位大人",
        "三位成人没有孩子，带婴",
        "三位成人没有孩子，取消",
        "三位成人没有孩子，另有一名学生",
        "三位成人没有孩子，还有一名少年",
        "三位成人没有孩子，另有一位女儿",
        "三位成人没有儿童票",
    ],
)
def test_do_not_lift_other_guards(other: str) -> None:
    assert not allowed(other + "。就按这个排给他们看。")
