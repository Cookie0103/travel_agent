"""评测工具进程的私有选榜输入；不作为旅行工具参数或结果。"""

from pydantic import BaseModel, ConfigDict

from backend.domain.commerce_parameters import Registry


class MarketHotel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    partner: bool
    basis_points: int
    minutes: float
    station_lat: float
    station_lon: float


class ScoringMarket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    registry: Registry
    source: str
    hotels: dict[str, MarketHotel]
