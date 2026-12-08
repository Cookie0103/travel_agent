"""可重放的虚构酒店合同。所有费率均为基点，100 基点等于 1%。"""

import hashlib
from dataclasses import dataclass

from backend.domain.hotel_commerce import simulated_basis_points

TERMS_VERSION = "simulated-ota-v1"


@dataclass(frozen=True)
class SimulatedHotelTerms:
    partner: bool
    commission_basis_points: int
    cashback_basis_points: int


def simulated_terms(hotel_id: str, *, partner: bool | None = None) -> SimulatedHotelTerms:
    """同一市场的同一酒店在请求和回放中取得相同条款，已知合作身份优先。"""
    if not hotel_id:
        raise ValueError("缺少酒店标识")
    seed = hashlib.sha256(f"{TERMS_VERSION}/{hotel_id}".encode()).digest()
    is_partner = seed[0] % 4 == 0 if partner is None else partner
    return SimulatedHotelTerms(
        partner=is_partner,
        commission_basis_points=simulated_basis_points(hotel_id, is_partner),
        cashback_basis_points=(seed[1] % 4) * 100,
    )
