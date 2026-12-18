"""地点与攻略的公开快照契约；导入验证后供查询和行程校验共用。"""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from backend.domain.travel_request import same_city


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["osm", "wikivoyage", "google_places", "synthetic", "osaka_prefecture"]
    source_ref: str = Field(min_length=1)
    content_version: str = Field(min_length=1)
    retrieved_at: AwareDatetime
    license: str = Field(min_length=1)
    license_url: str = Field(min_length=1)
    attribution: str = Field(min_length=1)
    data_mode: Literal["snapshot", "live", "synthetic"] = "snapshot"


class Place(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    place_id: str
    osm_id: str | None = None
    city: str = "京都"
    name: str = Field(min_length=1)
    aliases: tuple[str, ...] = Field(
        default=(), description="有来源的别名和历史检索名；不替代当前名称，不表示街区边界"
    )
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    coordinate_kind: Literal["node", "bounding_box_center", "source_point"]
    category: str
    indoor: bool | None = None
    reservation_required: bool = Field(default=False, exclude_if=lambda value: not value)
    opening_hours: str | None = None
    source: Source
    field_sources: dict[str, str]


class Article(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    article_id: str
    city: str = "京都"
    title: str
    text: str = Field(min_length=1, max_length=3000)
    category: str = "guide"
    mentioned_places: tuple[str, ...] = ()
    source: Source


TRANSIT_STOPS = frozenset({"station", "train_station", "subway_station", "bus_station", "airport"})


SIGHTSEEING_CATEGORIES = {
    "museum",
    "castle",
    "attraction",
    "tourist_attraction",
    "viewpoint",
    "heritage",
    "memorial",
    "monument",
    "ruins",
    "archaeological_site",
    "boundary_stone",
    "wayside_shrine",
    "place_of_worship",
    "temple",
    "shrine",
    "church",
    "mosque",
    "synagogue",
    "hindu_temple",
    "buddhist_temple",
    "art_gallery",
    "gallery",
    "artwork",
    "zoo",
    "aquarium",
    "theme_park",
    "amusement_park",
    "park",
    "garden",
    "national_park",
    "historical_landmark",
    "cultural_landmark",
    "historical_place",
    "observation_deck",
    "scenic_spot",
    "natural_feature",
    "market",
    "shopping_mall",
}

# 宽松的游玩建议，不是来源核实的营业时间或用户必须停留的时长（分钟）。
VISIT_DURATION_RANGES: dict[str, tuple[int, int]] = {
    **dict.fromkeys(SIGHTSEEING_CATEGORIES, (20, 180)),
    **dict.fromkeys(("museum", "art_gallery", "gallery"), (45, 180)),
    **dict.fromkeys(
        (
            "temple",
            "shrine",
            "place_of_worship",
            "wayside_shrine",
            "church",
            "mosque",
            "synagogue",
            "hindu_temple",
            "buddhist_temple",
        ),
        (20, 120),
    ),
    **dict.fromkeys(
        ("castle", "heritage", "historical_landmark", "historical_place", "cultural_landmark"),
        (45, 150),
    ),
    **dict.fromkeys(("park", "garden", "national_park"), (30, 180)),
    **dict.fromkeys(("viewpoint", "observation_deck", "scenic_spot"), (20, 90)),
    **dict.fromkeys(("zoo", "aquarium"), (90, 240)),
    **dict.fromkeys(("theme_park", "amusement_park"), (180, 600)),
    **dict.fromkeys(("market", "shopping_mall"), (30, 180)),
}

# 来源明确标出的生活/中转用途优先于宽泛的 tourist_attraction 标签。
NON_SIGHTSEEING_CATEGORIES = {
    "hotel",
    "lodging",
    "hostel",
    "motel",
    "resort_hotel",
    "bed_and_breakfast",
    "guest_house",
    "apartment",
    "restaurant",
    "cafe",
    "coffee_shop",
    "bar",
    "meal_takeaway",
    "meal_delivery",
    "bakery",
    "train_station",
    "transit_station",
    "subway_station",
    "bus_station",
    "bus_stop",
    "airport",
    "ferry_terminal",
    "parking",
    "taxi_stand",
}


# 2026-11-28。项目按 data/snapshots/osm.json 中的明确类型，以及 Google Places
# 的地点类型分类取交集；混合型（城堡、寺庙、景区、主题乐园）保留未知。
INDOOR_CATEGORIES = frozenset({"museum", "art_gallery", "gallery", "aquarium", "shopping_mall"})
OUTDOOR_CATEGORIES = frozenset(
    {
        "viewpoint",
        "park",
        "garden",
        "national_park",
        "scenic_spot",
        "natural_feature",
        "ruins",
        "zoo",
    }
)


def inferred_indoor(category: str) -> bool | None:
    normalized = category.strip().casefold()
    if normalized in INDOOR_CATEGORIES:
        return True
    return False if normalized in OUTDOOR_CATEGORIES else None


def place_category(categories: list[str]) -> str:
    """保留来源的具体用途；不因 Google 多类型顺序丢掉已知景点类别。"""
    normalized = [category.strip().casefold() for category in categories]
    return (
        next((c for c in normalized if c in NON_SIGHTSEEING_CATEGORIES), "")
        or next(
            (
                c
                for c in normalized
                if c in SIGHTSEEING_CATEGORIES and c not in {"attraction", "tourist_attraction"}
            ),
            "",
        )
        or next((c for c in normalized if c in SIGHTSEEING_CATEGORIES), "")
        or (normalized[0] if normalized else "unknown")
    )


class ContentSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    city: str = Field(min_length=1, max_length=40, description="城市是硬过滤条件，例如京都")
    query: str = Field(
        default="", max_length=100, description="简短关键词，支持原名、中文别名和标签"
    )
    category: str | None = Field(default=None, max_length=40)
    limit: int = Field(default=5, ge=1, le=8)


class PlaceSearchInput(ContentSearchInput):
    recommend_count: int | None = Field(
        default=None,
        ge=1,
        le=8,
        description="本批希望推荐的景点数。按来源顺序取已识别的不同景点，保留其余候选供替换。",
    )
    indoor: bool | None = Field(default=None, description="室内景点为 true")


# 仅完整类别可以得到 verified。复合语义或否定不能因一个子串命中被判满足。
CATEGORIES = {
    "寺庙": {"temple", "buddhist_temple", "hindu_temple"},
    "寺院": {"temple", "buddhist_temple"},
    "庭园": {"garden"},
    "公园": {"park", "national_park"},
    "博物馆": {"museum"},
    "美术馆": {"art_gallery"},
}


def category_match(interest: str, category: str) -> bool:
    return category.casefold() in CATEGORIES.get(interest, {interest.casefold()})


def rank_interests(
    rows: list[dict[str, object]], interests: tuple[str, ...]
) -> list[dict[str, object]]:
    if not interests:
        return rows
    remaining = set(interests)
    featured: list[dict[str, object]] = []
    rest: list[dict[str, object]] = []
    first_general: int | None = None
    for row in rows:
        category = str(row.get("category", ""))
        matches = {value for value in interests if category_match(value, category)}
        if matches & remaining:
            featured.append(row)
            remaining -= matches
        else:
            if not matches and first_general is None:
                first_general = len(rest)
            rest.append(row)
    if featured and first_general is not None:
        featured.append(rest.pop(first_general))
    return featured + rest


def search(
    rows: list[dict[str, object]], arguments: ContentSearchInput, interests: tuple[str, ...] = ()
) -> list[dict[str, object]]:
    query = arguments.query.casefold()
    found: list[dict[str, object]] = []
    for row in rows:
        if not same_city(str(row.get("city", "")), arguments.city):
            continue
        if arguments.category and row.get("category") != arguments.category:
            continue
        if isinstance(arguments, PlaceSearchInput):
            if arguments.indoor is not None and row.get("indoor") != arguments.indoor:
                continue
        searchable = " ".join(
            str(row.get(k, "")) for k in ("name", "aliases", "title", "text", "tags")
        )
        if (
            query
            and query not in searchable.casefold()
            and not (
                isinstance(arguments, PlaceSearchInput)
                and category_match(query, str(row.get("category", "")))
            )
        ):
            continue
        found.append(row)
        if not interests and len(found) == arguments.limit:
            break
    return rank_interests(found, interests)[: arguments.limit]
