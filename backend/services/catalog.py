"""真实目录查询及证据发布；复用领域搜索，结果交给工具/MCP，不在线抓取。"""

import copy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from backend.adapters import rurubu
from backend.domain.catalog import Article as Article
from backend.domain.catalog import (
    ContentSearchInput,
    Place,
    PlaceSearchInput,
    district_status,
    search,
)
from backend.domain.evidence import EvidenceKind, EvidenceRecord, evidence_conditions
from backend.domain.execution import RunContext
from backend.domain.external_data import ExternalDataError
from backend.domain.travel_request import TravelRequest, same_city
from backend.persistence.catalog import catalog_stamp, load_catalog
from backend.services.common import ServiceError, transaction
from backend.services.travel import TravelService

type CatalogData = dict[str, list[dict[str, object]]]
# 进程内缓存：库URL -> (目录指纹, 数据)。每次调用只查一次指纹，内容变化(导入/清理)即重载。
_CACHE: dict[str, tuple[tuple[int, int], CatalogData]] = {}


@dataclass(frozen=True)
class CatalogResult:
    collection: str
    rows: list[dict[str, object]]
    evidence: tuple[EvidenceRecord, ...]
    warnings: tuple[str, ...] = ()
    lookup_path: str | None = None


class CatalogService:
    def __init__(self, travel: TravelService) -> None:
        self.travel = travel

    async def articles(self) -> tuple[Article, ...]:
        """公开攻略只读；不创建业务身份、Evidence、任务或模型请求。"""
        data = await self._catalog()
        return tuple(Article.model_validate(row) for row in data["articles"])

    async def article(self, article_id: str) -> Article:
        articles = await self.articles()
        result = next((entry for entry in articles if entry.article_id == article_id), None)
        if result is None:
            raise ServiceError(404, "blocked", "攻略ID不存在")
        return result

    async def query(self, context: RunContext, arguments: ContentSearchInput) -> CatalogResult:
        current, data = await self._load(context)
        collection = "places" if isinstance(arguments, PlaceSearchInput) else "articles"
        if collection == "articles" and same_city(arguments.city, rurubu.CITY) and arguments.query:
            path, addresses = rurubu.lookup(arguments.query)
            by_address = {
                row["passage_address"]: row
                for row in data[collection]
                if same_city(str(row.get("city", "")), arguments.city)
                and row.get("passage_address")
                and (not arguments.category or row.get("category") == arguments.category)
            }
            hits = [by_address[a] for a in addresses if a in by_address]
            ordinary = search(
                [row for row in data[collection] if not row.get("passage_address")], arguments
            )
            result = await self._publish(
                context, current, collection, (hits + ordinary)[: arguments.limit]
            )
            return CatalogResult(collection, result.rows, result.evidence, lookup_path=path)
        district = None
        if isinstance(arguments, PlaceSearchInput) and current.day_districts:
            if not arguments.visit_date:
                raise ServiceError(
                    422, "validation", "已有逐日行政区要求，请指定到访日期 visit_date。"
                )
            district = next(
                (r.district for r in current.day_districts if r.date == arguments.visit_date), None
            )
            if district and not same_city(arguments.city, current.city or ""):
                raise ServiceError(422, "validation", "查询城市须与当日行政区所在城市一致。")
        district_note = (
            ("仅展示符合当日行政区且有归属证据的地点，缺数据的候选待核实。",) if district else ()
        )
        if collection == "places" and self.travel.live:
            google = self.travel.live.google
            if not google:
                raise ServiceError(503, "unavailable", "未配置 GOOGLE_MAPS_API_KEY")
            try:
                assert isinstance(arguments, PlaceSearchInput)
                places = await google.search_places(
                    arguments.city,
                    arguments.query,
                    8 if arguments.indoor is not None or district else arguments.limit,
                )
                if arguments.indoor is not None:
                    places = tuple(place for place in places if place.indoor == arguments.indoor)
                if district:
                    places = tuple(
                        p
                        for p in places
                        if district_status(p, arguments.city, district) == "verified"
                    )
                places = places[: arguments.limit]
                rows = [place.model_dump(mode="json") for place in places]
                result = await self._publish(context, current, collection, rows)
                point = google.points.get(arguments.city)
                return CatalogResult(
                    result.collection,
                    result.rows,
                    result.evidence,
                    ("目的地范围较大，请让用户指定具体城市或区域",)
                    if point and point.broad
                    else district_note,
                )
            except ExternalDataError as error:
                if error.validation:
                    raise ServiceError(422, "validation", str(error)) from None
                result = await self._publish(
                    context,
                    current,
                    collection,
                    search(data[collection], arguments, district=district),
                )
                return CatalogResult(
                    result.collection,
                    result.rows,
                    result.evidence,
                    (str(error), "实时查询失败，以下仅为历史快照结果") + district_note,
                )
        result = await self._publish(
            context, current, collection, search(data[collection], arguments, district=district)
        )
        if district_note:
            return CatalogResult(collection, result.rows, result.evidence, district_note)
        return result

    async def get(self, context: RunContext, collection: str, entity_id: str) -> CatalogResult:
        current, data = await self._load(context)
        if collection == "places" and entity_id.startswith("gplace:") and self.travel.live:
            if not self.travel.live.google:
                raise ServiceError(503, "unavailable", "未配置 GOOGLE_MAPS_API_KEY")
            try:
                place = await self.travel.live.google.details(entity_id, current.city or "")
            except ExternalDataError as error:
                raise ServiceError(503, "unavailable", str(error)) from None
            return await self._publish(
                context, current, collection, [place.model_dump(mode="json")]
            )
        key = "place_id" if collection == "places" else "article_id"
        rows = [row for row in data[collection] if row.get(key) == entity_id]
        if not rows:
            raise ServiceError(404, "blocked", "地点或攻略ID不存在")
        if address := rows[0].get("passage_address"):
            # 这一期仅一张跨页；只读同一篇原文、相邻锚点，目标段始终在首位。
            document = str(address).partition("#")[0]
            rows.extend(
                row
                for row in data[collection]
                if row.get(key) != entity_id
                and str(row.get("passage_address", "")).partition("#")[0] == document
            )
        return await self._publish(context, current, collection, rows)

    async def _load(
        self, context: RunContext
    ) -> tuple[TravelRequest, dict[str, list[dict[str, object]]]]:
        current = await self.travel.read_request(context)
        return current, await self._catalog()

    async def _catalog(self) -> CatalogData:
        key = self.travel.database.engine.url.render_as_string()
        async with transaction(self.travel.database) as db:
            stamp = await catalog_stamp(db)
            cached = _CACHE.get(key)
            if cached is not None and cached[0] == stamp:
                return cached[1]
            data = await load_catalog(db)
        if not any(data.values()):
            raise ServiceError(503, "unavailable", "目录尚未导入，请运行data.import_catalog")
        _CACHE[key] = (stamp, data)
        return data

    async def _publish(
        self,
        context: RunContext,
        current: TravelRequest,
        collection: str,
        rows: list[dict[str, object]],
    ) -> CatalogResult:
        kind: EvidenceKind = "place" if collection == "places" else "article"
        rows = copy.deepcopy(rows)  # 目录数据被进程内缓存共享，结果不得别名到缓存
        records: list[EvidenceRecord] = []
        for row in rows:
            entry = Place.model_validate(row) if kind == "place" else Article.model_validate(row)
            key = entry.place_id if isinstance(entry, Place) else entry.article_id
            now = datetime.now(UTC)
            records.append(
                EvidenceRecord.model_validate(
                    {
                        "entity_id": key,
                        "field_path": "catalog",
                        "value": row,
                        "kind": kind,
                        "request_revision": current.revision,
                        "conditions": evidence_conditions(current, kind),
                        "provider": entry.source.provider,
                        "source_ref": entry.source.source_ref,
                        "content_version": entry.source.content_version,
                        "retrieved_at": now,
                        "valid_until": now + timedelta(hours=24),
                        "data_mode": entry.source.data_mode,
                    }
                )
            )
        if records:
            await self.travel.record_evidence(context, records)
        return CatalogResult(collection, rows, tuple(records))
