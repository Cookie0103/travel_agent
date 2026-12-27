"""只有当前同行的明确陈述可修复年龄遗漏，疑问、条件、年龄冲突均保留原动作。"""

from datetime import date

import pytest

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.party_clause import PartyProgram, recover_clause
from eval.evolve.party_clause import experiment

DAY = date(2026, 10, 1)
PATCH = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": 2}})


@pytest.fixture(scope="module")
def program() -> PartyProgram:
    result, report = experiment()
    assert not report["fallback"] and not report["approved_for_production"]
    return result


@pytest.mark.parametrize(
    "text",
    [
        "东京两晚，我们两个都是成年人，明天会下雨吗？",
        "我和老婆都是大人，帮我规划一下行程？",
        "我们俩都成年了，能帮我排个行程吗？",
        "两个人一间房，没小孩，天气怎么样？",
        "有雨吗？这次没有儿童。",
        "我俩都是成年人，12 月 19 日在札幌只逛一天，坐公共交通。能查一下当天有没有雨雪？",
        "我俩都是成人，1月8号在京都玩一天。能看看当天有没有降雪？",
        "我和太太均为成人。请帮我安排酒店。",
        "同行全是成人，如果下雨就安排室内活动。",
        "两位都是成年人，天气不确定，帮我安排行程。",
        "我们全是成人，可以推荐几家酒店吗？",
        "我们全是成人，大阪3天2晚，先帮我看看天气？",
        "我跟太太都是大人，来东京玩两周，天气如何？",
        "全员成年，怎么规划行程？",
        "我们这次都是成年人，京都两晚，会下雨吗？",
    ],
)
def test_complete_only_the_missing_party_field(text: str, program: PartyProgram) -> None:
    current = TravelRequest()
    fixed, used = recover_clause(PATCH, text, current, DAY, program)
    assert used and fixed.explicit_fields == PATCH.explicit_fields
    assert fixed.set_fields == PATCH.set_fields.model_copy(update={"child_ages": ()})
    assert PATCH.set_fields.child_ages is None
    assert recover_clause(PATCH, text, current, DAY, PartyProgram()) == (PATCH, False)


@pytest.mark.parametrize(
    "text",
    [
        "京都，两个人，天气怎么样？",
        "我和太太出行，帮我规划一下行程？",
        "两个成人一间房，明天会下雨吗？",
        "你确定没有儿童吗？帮我看看天气。",
        "没有儿童？帮我规划行程。",
        "我俩都是成年人？12月19日在札幌只逛一天。能查一下当天有没有雨雪？",
        "我俩都是成年人，12月19日在札幌只逛一天，还有个婴儿。能查一下当天有没有雨雪？",
        "我俩都是成年人，12月19日在札幌只逛一天。能查一下当天有没有儿童票？",
        "我们都是成人，可能带小朋友，明天下雨吗？",
        "没有儿童票，天气怎么样？",
        "成人报价，都是成人，帮我规划一下行程？",
        "上次我们都是成人，这次天气如何？",
        "导游说，没小孩，哪里下雨？",
        "我看广告说‘都是成年人’，会下雨吗？",
        "他们都是成人，东京会下雨吗？",
        "朋友家只有成人，东京天气如何？",
        "如果没有儿童，天气好吗？",
        "没孩子，另外带一个小学生，帮我看天气？",
        "没孩子，带着7岁的侄女，帮我规划一下？",
        "没有儿童，先别记，帮我规划一下？",
        "都成年了？天气怎么样？",
        "全是成人，另外一个家庭呢？",
        "这次不是没有孩子，天气如何？",
        "全是成人，交通工具能带娃吗？",
        "我们全是成年人的话，天气如何？",
        "三人都是大人，帮我规划一下行程？",
        "两位成人，带着五岁小孩，天气如何？",
        "没有儿童，天气如何，能帮我问问儿子吗？",
        "没有孩子，查？",
        "没有孩子，可以安排吗？",
        "如果下雨，没有孩子，帮我排个行程？",
        "我们全是成人，2到8，天气如何？",
        "没小孩，查一查孩子的天气预报？",
        "朋友全是成人，明天下雪吗？",
        "一定全是成人？会下雨吗？",
        "有人说没孩子，帮我规划行程？",
        "我们都是成人，有空再说，天气如何？",
    ],
)
def test_no_inference_or_decontextualization(text: str, program: PartyProgram) -> None:
    assert recover_clause(PATCH, text, TravelRequest(), DAY, program) == (PATCH, False)


def test_previous_actor_state_and_explicitness_are_immutable(program: PartyProgram) -> None:
    text = "我和妻子都是大人，东京会下雨吗？"
    for current in (
        TravelRequest(revision=1),
        TravelRequest(adults=2),
        TravelRequest(child_ages=(4,)),
        TravelRequest(child_ages=()),
        TravelRequest(hard_constraints=("需要儿童床",)),
        TravelRequest(soft_constraints=("带娃出行",)),
    ):
        assert recover_clause(PATCH, text, current, DAY, program)[0] is PATCH
    for delta in (
        {"set": {"adults": 2, "child_ages": [5]}},
        {"set": {"adults": 2, "child_ages": []}},
        {"set": {"adults": 2, "rooms": 4}},
        {"set": {"adults": 2}, "clear": ["child_ages"]},
    ):
        patch = ConversationRequestPatch.model_validate({"expected_revision": 0, **delta})
        assert recover_clause(patch, text, TravelRequest(), DAY, program)[0] is patch


@pytest.mark.parametrize(
    "text",
    [
        "三人，我俩都成年了，能帮我规划行程吗？",
        "三个人，我和太太均为成人，天气如何？",
        "我俩都是大人，三人，帮我规划行程。",
        "我们俩，三个人均为成年人，天气如何？",
    ],
)
def test_pair_does_not_cover_the_third_person(text: str, program: PartyProgram) -> None:
    patch = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"rooms": 1}})
    assert recover_clause(patch, text, TravelRequest(), DAY, program) == (patch, False)
