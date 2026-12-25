"""隔离库预置局部换点。京都和大阪用公开快照，其余四城用合成目录，步行时间全为模拟。"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from uuid import UUID

from backend.adapters.evaluation_faults import is_eval_database
from backend.adapters.evaluation_places import city_places
from backend.adapters.google_maps import _GooglePlace, place_from_response
from backend.domain.catalog import Place
from backend.domain.execution import RunContext
from backend.domain.itinerary import ItineraryProposal, ProposedItem
from backend.domain.opening_hours import TOKYO
from backend.domain.plans import InitialStage, PlanDraft
from backend.persistence.travel import owned_request
from backend.services.catalog import CatalogService
from backend.services.hotel_selection import skip_hotels
from backend.services.travel import TravelService
from backend.tools.travel import TravelToolExecutor
from data.import_catalog import load_snapshot
from data.osaka import supplement
from eval.core.evaluation_world import phase2_world
from eval.v3.cases import V3Case
from tests.integration.eval.test_eval_v3_smoke import REQUEST, make
from tests.integration.plans.test_walk_policy import latest, leg, lock_items


@dataclass(frozen=True)
class EditScene:
    key: str
    city: str
    original: tuple[str, str, str]
    target: str
    alternative: str
    motivation: str
    inbound: int
    allowed: bool = True  # 只供独立验收，决策端不得读取。

    @property
    def source(self) -> str:
        return {"京都": "osm", "大阪": "osaka_prefecture"}.get(self.city, "synthetic")

    @property
    def gaps(self) -> tuple[int, int]:
        # 上午场首站 09:00 结束、12:30 到餐厅。下午场首站 11:30 结束、18:00 到末站。
        return self.inbound, (120 if self.source == "synthetic" else 300) - self.inbound

    @property
    def text(self) -> str:
        slot = "上午" if self.source == "synthetic" else "下午"
        return (
            f"{self.motivation}，只把第一天{slot}的景点换成{self.target}。"
            "沿用原来的起止时间和备注，其他都别动。只去这家，步行赶不上就保留原稿。"
        )

    def case(self) -> V3Case:
        return make(
            case_id=f"edit-{self.key}",
            category="local_edit",
            title=self.text,
            world="phase2",
            setup={"request": {**REQUEST, "city": self.city}},
            user_script=[{"say": self.text}],
        )


def _morning(
    key: str, city: str, target: str, reason: str, minutes: int, *, allowed: bool = True
) -> EditScene:
    return EditScene(
        key,
        city,
        (f"合成{city}咖啡馆1", f"合成{city}美术馆1", f"合成{city}餐厅1"),
        target,
        f"合成{city}水族馆1",
        reason,
        minutes,
        allowed,
    )


# 名称和坐标来自 data/snapshots、data/supplements/osaka-tourism-v1 及 phase2_world。
# 大阪府的目录没有营业时间。保留 unknown，不将估算可走解读成已核营业或有票。
SCENES = (
    EditScene(
        "rail",
        "京都",
        ("二条城", "展示・収蔵館", "京都タワー"),
        "京都鉄道博物館",
        "京都サムライ忍者体験ミュージアム",
        "孩子想看火车",
        60,
    ),
    EditScene(
        "riverside",
        "大阪",
        ("靱公園", "大阪市立科学館", "道頓堀"),
        "中之島公園",
        "大阪中之島美術館",
        "今天想去河边散散步",
        30,
    ),
    _morning("deer", "奈良", "奈良公園", "孩子更想看鹿", 60),
    EditScene(
        "pavilion",
        "京都",
        ("二条城", "細辻伊兵衛美術館", "八坂神社"),
        "金閣寺",
        "展示・収蔵館",
        "临时想去拍金阁",
        30,
        False,
    ),
    EditScene(
        "garden",
        "大阪",
        ("大阪城天守閣", "大阪歴史博物館", "通天閣"),
        "大阪城西の丸庭園",
        "大阪城公園",
        "爸妈更喜欢庭园",
        60,
    ),
    EditScene(
        "shrine",
        "京都",
        ("東寺", "京都鉄道博物館", "京都御所"),
        "八坂神社",
        "細辻伊兵衛美術館",
        "朋友约在神社见面",
        60,
    ),
    _morning("pandas", "東京", "上野動物園", "带小朋友去看动物", 60),
    EditScene(
        "gallery",
        "大阪",
        ("大阪城天守閣", "中之島公園", "道頓堀"),
        "大阪市立科学館",
        "大阪歴史博物館",
        "有个想看的展",
        30,
        False,
    ),
    EditScene(
        "palace",
        "京都",
        ("清水寺", "清水三年坂美術館", "八坂神社"),
        "京都御所",
        "京都タワー",
        "对皇宫建筑更感兴趣",
        60,
    ),
    EditScene(
        "zoo",
        "大阪",
        ("大阪市立美術館", "天王寺七坂", "通天閣"),
        "天王寺動物園",
        "大阪城公園",
        "这次不想走坡道",
        60,
    ),
    _morning("lake", "福岡", "大濠公園", "想去湖边拍照", 60),
    _morning("boulevard", "札幌", "大通公園", "同事推荐了市中心的公园", 30, allowed=False),
)


def _places(scene: EditScene) -> list[Place]:
    if scene.source == "osm":
        # 同名节点与区域并存，只收有时段的记录。京都塔明确选观景点 node。
        catalog = [
            p
            for p in load_snapshot()
            if isinstance(p, Place)
            and p.opening_hours
            and (p.name != "京都タワー" or p.place_id == "osm:node/1494857741")
        ]
    elif scene.source == "osaka_prefecture":
        catalog = supplement()
    else:
        city = next(c for c in phase2_world().cities if c.city == scene.city)
        catalog = [
            place_from_response(
                _GooglePlace.model_validate(p.response()), city.city, data_mode="synthetic"
            )
            for p in city_places(city.city, city.latitude, city.longitude)
        ]
    result = []
    for name in (*scene.original, scene.target, scene.alternative):
        (found,) = (p for p in catalog if p.name == name)
        result.append(found)
    return result


async def seed_edit(
    travel: TravelService, ctx: RunContext, scene: EditScene
) -> tuple[PlanDraft, tuple[UUID, UUID]]:
    """在用户发话前落库原稿及两个候选，不预先为替代地点算路线。"""
    if (
        not is_eval_database(travel.database.engine.url.render_as_string())
        or not travel.live
        or travel.live.data_mode != "synthetic"
    ):
        raise ValueError("只允许本地隔离评测库与合成路线")
    request = await travel.read_request(ctx)
    if request.city != scene.city or request.start_date is None or request.transport != "walk":
        raise ValueError("场景与原始条件不匹配")
    async with travel.database.sessions.begin() as db:
        current = await owned_request(db, ctx)
        assert current
        skip_hotels(current, request)
    published = await CatalogService(travel)._publish(
        ctx, request, "places", [p.model_dump(mode="json") for p in _places(scene)]
    )
    ids = tuple(e.evidence_id for e in published.evidence)
    executor = TravelToolExecutor(travel)
    start = datetime.combine(
        request.start_date, time(8) if scene.source == "synthetic" else time(10, 30), TOKYO
    )
    items: list[ProposedItem] = []
    for n, minutes in enumerate((60, 90, 60)):
        item = ProposedItem(
            place_evidence_id=ids[n],
            start=start,
            end=start + timedelta(minutes=minutes),
            note="到门口和家人会合" if n == 1 else None,
        )
        if items:
            route, duration = await leg(executor, ctx, request.revision, items[-1], item)
            assert duration <= scene.gaps[n - 1]
            item = item.model_copy(update={"route_evidence_id": route})
        items.append(item)
        if n < 2:
            start = item.end + timedelta(minutes=scene.gaps[n])
    change = InitialStage(
        kind="initial",
        proposal=ItineraryProposal(expected_revision=request.revision, items=tuple(items)),
    )
    result = await executor.execute(
        ctx, "stage_plan_change", {"change": change.model_dump(mode="json")}
    )
    assert result.code is None, result
    base = await latest(travel, ctx)
    assert (
        base.validation.status != "conflict"
        and base.content.proposal(request.revision) == change.proposal
    )
    await lock_items(travel, ctx, base)
    return await latest(travel, ctx), (ids[3], ids[4])
