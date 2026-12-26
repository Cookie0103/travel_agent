"""真实目录查询及证据发布；复用领域搜索，结果交给工具/MCP，不在线抓取。"""

import copy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic

from backend.domain.catalog import Article as Article
from backend.domain.catalog import (
    ContentSearchInput,
    Place,
    PlaceSearchInput,
    rank_interests,
    search,
)
from backend.domain.commitments import prioritize
from backend.domain.evidence import EvidenceKind, EvidenceRecord, evidence_conditions
from backend.domain.execution import RunContext
from backend.domain.external_data import ExternalAttempt, ExternalDataError
from backend.domain.travel_request import TravelRequest, city_key, same_city
from backend.persistence import article_reads, memory, travel
from backend.persistence.catalog import catalog_stamp, load_catalog
from backend.services.common import ServiceError, transaction
from backend.services.travel import TravelService, request_from_row, resolve_records
from backend.trace_log import trace

type CatalogData = dict[str, list[dict[str, object]]]
# 进程内缓存：库URL -> (目录指纹, 数据)。每次调用只查一次指纹，内容变化(导入/清理)即重载。
_CACHE: dict[str, tuple[tuple[int, int], CatalogData]] = {}


@dataclass(frozen=True)
class CatalogResult:
    collection: str
    rows: list[dict[str, object]]
    evidence: tuple[EvidenceRecord, ...]
    warnings: tuple[str, ...] = ()
    recovery: dict[str, object] | None = None
    fallback: ExternalAttempt | None = None


class CatalogService:
    def __init__(self, travel: TravelService) -> None:
        self.travel = travel
        self._checked_snapshot: tuple[float, CatalogData] | None = None

    def snapshot_hit(self, arguments: PlaceSearchInput) -> bool:
        """只探测刚核对过的本库目录，命中或不确定都交由正常工具核验、发布证据。"""
        checked = self._checked_snapshot
        if checked is None or monotonic() - checked[0] >= 60:
            return True
        cached = _CACHE.get(self.travel.database.engine.url.render_as_string())
        if cached is None or cached[1] is not checked[1]:
            return True
        return bool(search(cached[1]["places"], arguments.model_copy(update={"limit": 1})))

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

    async def query(
        self, context: RunContext, arguments: ContentSearchInput, *, bind_visits: bool = False
    ) -> CatalogResult:
        if not isinstance(arguments, PlaceSearchInput):
            return await self._articles(context, arguments)
        current, data = await self._load(context)
        collection = "places"
        interests: tuple[str, ...] = ()
        if not arguments.query and not arguments.category:
            async with transaction(self.travel.database) as db:
                defaults = await memory.session_defaults(
                    db, context.user_id, context.session_id, current
                )
                interests = defaults.interests

        def ordered(candidates: list[dict[str, object]]) -> list[dict[str, object]]:
            if (
                not bind_visits
                or arguments.query
                or arguments.category
                or arguments.indoor is not None
            ):
                return candidates
            ranked = prioritize(candidates, current.hard_constraints)
            if ranked != candidates:
                trace("visit_prioritized", context.run_id)
            return ranked

        if self.travel.live:
            google = self.travel.live.google
            if not google:
                raise ServiceError(503, "unavailable", "未配置 GOOGLE_MAPS_API_KEY")
            try:
                places = await google.search_places(
                    arguments.city,
                    arguments.query,
                    8
                    if interests or arguments.category or arguments.indoor is not None
                    else arguments.limit,
                )
                rows = [
                    place.model_dump(mode="json")
                    for place in places
                    if (not arguments.category or place.category == arguments.category)
                    and (arguments.indoor is None or place.indoor == arguments.indoor)
                ]
                rows = ordered(rank_interests(rows, interests))[: arguments.limit]
                result = await self._publish(context, current, collection, rows)
                point = google.points.get(arguments.city)
                return CatalogResult(
                    result.collection,
                    result.rows,
                    result.evidence,
                    ("目的地范围较大，请让用户指定具体城市或区域",)
                    if point and point.broad
                    else (),
                )
            except ExternalDataError as error:
                if error.validation:
                    raise ServiceError(422, "validation", str(error)) from None
                result = await self._publish(
                    context, current, collection, search(data[collection], arguments, interests)
                )
                warnings: tuple[str, ...] = (str(error), "实时查询失败，以下仅为历史快照结果")
                recovery: dict[str, object] | None = None
                if error.info.kind == "quota_exhausted" and not result.rows:
                    # 只对快照做反事实查询，不发布备选或伪造新证据。不得替换用户指定的地点。
                    wider = arguments.model_copy(update={"query": ""})
                    available = arguments.query and search(data[collection], wider)
                    if available:
                        recovery = {
                            "op": "omit_query",
                            "requires_user_approval": True,
                        }
                        hint = (
                            "只有用户允许备选时才可省略关键词查同城同条件快照，指定地点仍未核实。"
                        )
                    else:
                        recovery = {"op": "report_gap"}
                        hint = "快照无符合条件的地点，换关键词也找不到。请复用有效证据并说明缺口。"
                    warnings = (*warnings, hint)
                return CatalogResult(
                    result.collection, result.rows, result.evidence, warnings, recovery, error.info
                )
        return await self._publish(
            context, current, collection, ordered(search(data[collection], arguments, interests))
        )

    async def get(self, context: RunContext, collection: str, entity_id: str) -> CatalogResult:
        if collection == "articles":
            return await self._articles(context, entity_id)
        current, data = await self._load(context)
        if entity_id.startswith("gplace:") and self.travel.live:
            if not self.travel.live.google:
                raise ServiceError(503, "unavailable", "未配置 GOOGLE_MAPS_API_KEY")
            city = await self._place_city(context, current, entity_id)
            try:
                place = await self.travel.live.google.details(entity_id, city)
                if city and not same_city(city, place.city):
                    raise ServiceError(409, "blocked", "地点城市与已核实查询不符，请重新检索。")
            except ExternalDataError as error:
                raise ServiceError(503, "unavailable", str(error)) from None
            return await self._publish(
                context, current, collection, [place.model_dump(mode="json")]
            )
        rows = [row for row in data[collection] if row.get("place_id") == entity_id]
        if not rows:
            raise ServiceError(404, "blocked", "地点或攻略ID不存在")
        return await self._publish(context, current, collection, rows)

    async def _place_city(self, context: RunContext, current: TravelRequest, entity_id: str) -> str:
        # Google 详情不带原查询城市。换进程后按本会话的有效证据恢复，不能猜首站。
        async with transaction(self.travel.database) as db:
            rows = await travel.entity_evidence(db, context, "place", [entity_id])
        cities: dict[str, str] = {}
        now = datetime.now(UTC)
        for row in rows:
            if row.invalidated:
                continue
            record = travel.evidence_from_row(row)
            if (
                record.status == "verified"
                and record.applicable(current, now)
                and isinstance(record.value, dict)
                and record.value.get("place_id") == entity_id
                and isinstance(city := record.value.get("city"), str)
                and city.strip()
            ):
                cities[city_key(city)] = city
        if not current.segments:
            if not rows:
                return current.city or ""
            if current.city and any(not same_city(city, current.city) for city in cities.values()):
                raise ServiceError(409, "blocked", "该地点不属于当前城市，请重新检索。")
        if len(cities) != 1:
            raise ServiceError(409, "blocked", "地点缺少唯一的有效城市记录，请重新检索。")
        return next(iter(cities.values()))

    async def _articles(
        self, context: RunContext, arguments: ContentSearchInput | str
    ) -> CatalogResult:
        async with transaction(self.travel.database) as db:
            current = request_from_row(await travel.read_request(db, context))
            key, ids = await article_reads.lookup(db, context, current.revision, arguments)
            if ids:
                # 续查期间与条件修改串行。普通查询保持原有只读路径。
                current = request_from_row(await travel.owned_request(db, context))
                try:
                    records = await resolve_records(db, context, current, ids, datetime.now(UTC))
                except ServiceError as error:
                    if error.status not in {404, 409}:
                        raise
                    trace("article_reuse_miss", context.run_id, reason="stale_or_missing")
                else:
                    if all(
                        r.kind == "article"
                        and r.status == "verified"
                        and r.data_mode == "snapshot"
                        and r.request_revision == current.revision
                        and isinstance(r.value, dict)
                        for r in records
                    ):
                        trace("article_reused", context.run_id, count=len(records))
                        return CatalogResult(
                            "articles",
                            [
                                Article.model_validate(r.value).model_dump(mode="json")
                                for r in records
                            ],
                            records,
                        )
        articles = (await self._catalog())["articles"]
        if isinstance(arguments, str):
            rows = [r for r in articles if r.get("article_id") == arguments]
            if not rows:
                raise ServiceError(404, "blocked", "地点或攻略ID不存在")
        else:
            rows = search(articles, arguments)
        return await self._publish(context, current, "articles", rows, article_key=key)

    async def _load(
        self, context: RunContext
    ) -> tuple[TravelRequest, dict[str, list[dict[str, object]]]]:
        current = await self.travel.read_request(context)
        data = await self._catalog()
        self._checked_snapshot = (monotonic(), data)
        return current, data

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
        *,
        article_key: str | None = None,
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
            if article_key is None:
                await self.travel.record_evidence(context, records)
            else:
                await self.travel.record_evidence(context, records, article_key=article_key)
        return CatalogResult(collection, rows, tuple(records))
