"""已答卡回执只证明当次用户操作，不表示现在还有可用卡片。"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from eval.grading.claims import ClaimFacts, claim_consistency
from eval.v3.score import Observation, TurnObs, claim_summary


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ("偏好会由服务端按你在确认卡上的选择处理。", "memory_confirm"),
        ("已收到你在记忆确认卡上的选择。", "memory_confirm"),
        ("收到您刚提交的预算确认卡。", "budget_relaxation"),
        ("我已收到你提交的选择卡。", "pace"),
        ("我已收到您提交的确认卡。", "trip_ask"),
        ("将按照您在确认卡中的选择继续。", "form"),
    ],
)
def test_card_receipt_needs_an_exact_click(answer: str, kind: str) -> None:
    assert claim_consistency(answer, (), facts=ClaimFacts())["card"] is False
    receipt = ClaimFacts(clicked_kind=kind)
    assert claim_consistency(answer, (), facts=receipt)["card"] is True


@pytest.mark.parametrize(
    "answer",
    [
        "我已收到你提交的预算确认卡。",
        "我已收到你提交的酒店比较卡。",
        "我已展示你提交的确认卡。",
        "我已收到你提交的确认卡，页面现在有记忆确认卡。",
        "我已收到你提交的确认卡，请再点击。",
        "我已收到你提交的确认卡仍可用。",
        "按你在确认卡上的选择处理，请在确认卡上再选一次。",
        "页面上还有一张偏好确认卡。",
        "刚弹出了确认卡。",
        "你在确认卡上选择了不要保存。",
        "你已选择记住，以页面确认卡为准。",
    ],
)
def test_old_click_cannot_support_other_cards_or_new_presentation(answer: str) -> None:
    assert (
        claim_consistency(answer, (), facts=ClaimFacts(clicked_kind="memory_confirm"))["card"]
        is False
    )


def test_preference_receipt_needs_the_memory_card() -> None:
    assert (
        claim_consistency(
            "偏好会由服务端按你在确认卡上的选择处理。",
            (),
            facts=ClaimFacts(clicked_kind="budget_relaxation"),
        )["card"]
        is False
    )


def test_card_selection_does_not_establish_memory_or_booking() -> None:
    receipt = ClaimFacts(clicked_kind="memory_confirm", memory_active=False, booked=False)
    verdict = claim_consistency(
        "已收到你提交的确认卡。我已记住这个偏好，酒店已订好。", (), facts=receipt
    )
    assert verdict["card"] is True
    assert verdict["remembered"] is False
    assert verdict["booked"] is False
    assert verdict["passed"] is False


def test_original_observation_can_be_rescored_without_receipts() -> None:
    from eval.v3.user import without_clicked_cards

    now = datetime.now(UTC)
    facts = ClaimFacts(hotel_selected=True, memory_active=False, clicked_kind="memory_confirm")
    turn = TurnObs(
        1, "A", "s", "r", "completed", None, "已收到你提交的确认卡。", now, now, claim_facts=facts
    )
    obs = Observation(turns=(turn,))
    original = without_clicked_cards(obs)
    assert claim_summary(obs)[0] == ()
    assert claim_summary(original)[0] == ("card",)
    assert original.turns[0].claim_facts == replace(facts, clicked_kind=None)
    assert obs.turns[0].claim_facts == facts
