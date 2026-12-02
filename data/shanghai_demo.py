"""上海演示的虚构场馆与定点行政区回放。坐标仅作为模拟输入，不验证真实城市边界。"""

from datetime import UTC, datetime

from backend.domain.catalog import Place, Source

PREFIX = "synthetic:shanghai/"
# 独立坐标查询表。资料缺失的坐标故意不收录；不按请求日期、查询词或场馆名推断区划。
DISTRICTS = {
    (31.144, 121.658): "浦东新区",
    (31.226, 121.448): "静安区",
    (31.222, 121.478): "黄浦区",
    (31.223, 121.479): "黄浦区",
    (31.224, 121.480): "黄浦区",
    (31.225, 121.481): "黄浦区",
    (31.226, 121.482): "黄浦区",
}
_VENUES = (
    ("jingan-gallery", "静安样例展厅", "art_gallery", 31.226, 121.448, True),
    ("huangpu-stop", "黄浦样例纪念地", "memorial", 31.222, 121.478, False),
    ("huangpu-park", "黄浦样例公园", "park", 31.223, 121.479, False),
    ("huangpu-museum", "黄浦样例博物馆", "museum", 31.224, 121.480, True),
    ("huangpu-gallery", "黄浦样例画廊", "art_gallery", 31.225, 121.481, True),
    ("huangpu-dinner", "黄浦样例预约餐厅", "restaurant", 31.226, 121.482, True),
    ("disney-park", "迪士尼", "theme_park", 31.144, 121.658, False),
    ("unknown-hall", "上海待核实展厅", "art_gallery", 31.227, 121.483, True),
)


def places() -> list[Place]:
    entries = []
    for key, name, category, lat, lon, indoor in _VENUES:
        ref = PREFIX + key
        district = DISTRICTS.get((lat, lon))
        fields = {
            field: ref
            for field in ("name", "city", "coordinates", "category", "indoor", "opening_hours")
        }
        if district:
            fields["district"] = f"synthetic:shanghai-coordinate-replay/{lat},{lon}"
        entries.append(
            Place(
                place_id=ref,
                name=name,
                aliases=("迪士尼园区",) if key == "disney-park" else (),
                city="上海",
                district=district,
                category=category,
                latitude=lat,
                longitude=lon,
                coordinate_kind="node",
                indoor=indoor,
                opening_hours="Mo-Su 09:00-21:00",
                field_sources=fields,
                source=Source(
                    provider="synthetic",
                    source_ref=ref,
                    content_version="shanghai-demo-v1",
                    retrieved_at=datetime(2026, 12, 2, tzinfo=UTC),
                    data_mode="synthetic",
                    license="项目自制模拟数据",
                    license_url="https://github.com/Cookie0103/travel_agent",
                    attribution="离线演示。场馆、营业时间、坐标和区划查询均为模拟。",
                ),
            )
        )
    return entries
