"""显式非合作和来源未知不能共用一种状态。"""

from backend.tools.travel import quote_brief


def test_brief_does_not_turn_unknown_partnership_into_false() -> None:
    assert "partner" not in quote_brief({})
    assert "partner" not in quote_brief({"partner": None})
    assert quote_brief({"partner": False}) == {"partner": False}
    assert quote_brief({"partner": True, "partner_label": "合作酒店"}) == {
        "partner": True,
        "partner_label": "合作酒店",
    }
