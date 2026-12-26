"""隔离评测的地点重试候选。只检查本轮相邻的两个请求，不维护额度和目录缓存。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from time import monotonic
from typing import Literal

from pydantic import ValidationError

from backend.adapters.external_api import ApiUsage
from backend.adapters.google_maps import GoogleMaps
from backend.adapters.live_data import LiveData
from backend.domain.catalog import PlaceSearchInput
from backend.domain.execution import RunContext
from backend.tools.contracts import ToolResult
from backend.tools.search_progress import SearchProgress

type Action = Literal["inherit", "repeat", "probe"]


@dataclass(frozen=True)
class LookupProgram:
    report_gap: Action = "inherit"
    omit_query: Action = "inherit"


def before_retry(
    program: LookupProgram,
    previous: PlaceSearchInput,
    result: ToolResult,
    current: PlaceSearchInput,
    *,
    places_blocked: bool,
    snapshot_hit: Callable[[PlaceSearchInput], bool] | None,
) -> ToolResult | None:
    """仅在相同执行器内，调用方已核实 places 本身仍然不可用时提前止损。

    不可据上次外部失败推断当前额度，geocode 拒绝也不代表 places 不可用。
    返回 None 交回原流程。snapshot_hit 必须对过期或未知目录返回 True。
    """
    attempt = result.external
    if (
        places_blocked is not True
        or snapshot_hit is None
        or result.data_mode != "snapshot"
        or not result.model_data
        or result.model_data.get("places")
        or not attempt
        or attempt.kind != "quota_exhausted"
        or attempt.cap_scope != "daily"
        or attempt.attempts
        or attempt.limit is None
        or attempt.used != attempt.limit
    ):
        return None
    recovery = result.model_data.get("recovery")
    if recovery == {"op": "report_gap"}:
        action = program.report_gap
    elif recovery == {"op": "omit_query", "requires_user_approval": True}:
        action = program.omit_query
    else:
        return None
    if action != "probe" and not (
        action == "repeat" and previous.query.casefold() == current.query.casefold()
    ):
        return None
    # 复用现有的回执、硬条件、宽搜和目录探测规则。局部重放不改变实际计数与锁。
    branch = SearchProgress(1, snapshot_hit)
    branch.observe("search_places", result, previous.model_dump())
    return branch.skip("search_places", current.model_dump())


@dataclass(frozen=True)
class _Lookup:
    context: RunContext
    search: PlaceSearchInput
    source: GoogleMaps
    cap: int
    day: date
    started: float


class LookupGate:
    """每个执行器一份。只记上次真实执行，跳过的调用不能延长有效期。"""

    def __init__(self, program: LookupProgram) -> None:
        self.program = program
        self._pending: _Lookup | None = None
        self._prior: tuple[_Lookup, ToolResult] | None = None

    def before(
        self,
        context: RunContext,
        name: str,
        arguments: dict[str, object],
        live: LiveData | None,
        snapshot_hit: Callable[[PlaceSearchInput], bool] | None,
    ) -> ToolResult | None:
        prior, self._prior = self._prior, None
        pending, self._pending = self._pending, None
        # 并发查询没有可靠的相邻先后关系。交还执行器，不串行化无关工具。
        if (
            pending is not None
            or name != "search_places"
            or live is None
            or live.data_mode != "live"
            or not isinstance(live.google, GoogleMaps)
            or live.google.data_mode != "live"
            or not isinstance(live.usage, ApiUsage)
            or live.google.usage is not live.usage
            or snapshot_hit is None
        ):
            return None
        try:
            current = PlaceSearchInput.model_validate(arguments)
        except ValidationError:
            return None
        cap = live.usage.daily.get("places")
        if type(cap) is not int or cap < 0:
            return None
        day = datetime.now(UTC).date()
        now = monotonic()
        if prior:
            previous, result = prior
            if (
                previous.context == context
                and previous.source is live.google
                and previous.cap == cap
                and previous.day == day
                and 0 <= now - previous.started < 60
            ):
                skipped = before_retry(
                    self.program,
                    previous.search,
                    result,
                    current,
                    places_blocked=live.usage.daily_denied("places"),
                    snapshot_hit=snapshot_hit,
                )
                if skipped:
                    self._prior = prior
                    return skipped
        self._pending = _Lookup(context, current, live.google, cap, day, now)
        return None

    def after(
        self, context: RunContext, name: str, arguments: dict[str, object], result: ToolResult
    ) -> None:
        pending, self._pending = self._pending, None
        if (
            not pending
            or name != "search_places"
            or context != pending.context
            or result.code is not None
            or not result.empty
            or not result.external
            or result.external.kind != "quota_exhausted"
        ):
            return
        try:
            current = PlaceSearchInput.model_validate(arguments)
        except ValidationError:
            return
        if current == pending.search:
            self._prior = (pending, result)
