"""固定虚构合同的版本、单位和来源，使同一次展示可以重放。"""

import pytest

from backend.domain.hotel_terms import TERMS_VERSION, SimulatedHotelTerms, simulated_terms


def test_mock_terms_preserve_the_market_and_frozen_partner_flag() -> None:
    assert TERMS_VERSION == "simulated-ota-v1"
    assert simulated_terms("fixture:C") == SimulatedHotelTerms(True, 1338, 200)
    assert simulated_terms("fixture:C", partner=False) == SimulatedHotelTerms(False, 1038, 200)
    assert simulated_terms("fixture:B") == SimulatedHotelTerms(False, 1101, 100)
    with pytest.raises(ValueError, match="酒店标识"):
        simulated_terms("")
