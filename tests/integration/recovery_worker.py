"""真实杀进程实验的私有子进程；连接串只读stdin，不输出业务原文。"""

import asyncio
import json
import sys
import threading
from uuid import UUID

from sqlalchemy import make_url

from backend.domain.booking import OrderInput, SupplierOrder
from backend.domain.execution import RunContext, RuntimeEvent
from backend.domain.plans import StageInput
from backend.domain.travel_request import RequestPatch
from backend.persistence.database import Database
from backend.services.bookings import BookingService
from backend.services.catalog import CatalogData, CatalogService
from backend.services.plans import PlanService
from backend.services.travel import TravelService
from backend.tools.execution import execute_observed
from backend.tools.travel import DEFINITIONS, TravelToolExecutor
from mock_supplier.service import SupplierService
from tests.support.clock import fixture_travel_calendar
from tests.support.runner import selector_runner


async def execute(payload: dict[str, object]) -> None:
    database = Database(make_url(str(payload["dsn"])))
    context = RunContext(UUID(str(payload["user_id"])), UUID(str(payload["session_id"])))
    service = TravelService(database)
    if payload["mode"] == "patch":
        await service.patch_request(context, RequestPatch.model_validate(payload["arguments"]))
    elif payload["mode"] == "stage":
        await PlanService(service).stage(context, StageInput.model_validate(payload["arguments"]))
    elif payload["mode"] == "parallel_articles":
        arguments = payload["arguments"]
        assert isinstance(arguments, dict)
        context = RunContext(context.user_id, context.session_id, UUID(arguments["run_id"]))
        first = arguments["first"]
        waiting = asyncio.Event()

        class PausedCatalog(CatalogService):
            async def _catalog(self) -> CatalogData:
                waiting.set()
                await asyncio.Event().wait()
                raise RuntimeError("unreachable")

        async def read(name: str, params: dict[str, object]) -> None:
            tools = TravelToolExecutor(service)
            if name != first:
                tools.catalog = PausedCatalog(service)
            result = await tools.execute(context, name, params)
            assert result.code is None and result.evidence_ids
            await waiting.wait()
            print("committed", flush=True)

        await asyncio.gather(*(read(n, a) for n, a in arguments["calls"].items()))
    elif payload["mode"] == "stage_before_event":
        arguments = payload["arguments"]
        assert isinstance(arguments, dict)
        context = RunContext(context.user_id, context.session_id, UUID(arguments.pop("run_id")))
        stage = next(d for d in DEFINITIONS if d.name == "stage_plan_change")

        def pause(event: RuntimeEvent) -> None:
            if event.kind == "tool_finished" and event.code is None:
                print("committed", flush=True)
                threading.Event().wait()

        await execute_observed(
            TravelToolExecutor(service), context, stage.name, arguments, pause, definition=stage
        )
        raise RuntimeError("暂存未提交")
    elif payload["mode"] in {"confirm_before_order", "confirm_after_order"}:

        class PausedSupplier(SupplierService):
            async def order(self, body: OrderInput) -> SupplierOrder:
                if payload["mode"] == "confirm_after_order":
                    await super().order(body)
                print("committed", flush=True)
                await asyncio.Event().wait()
                raise RuntimeError("unreachable")

        arguments = payload["arguments"]
        assert isinstance(arguments, dict)
        await BookingService(service, PausedSupplier(database)).confirm(
            context.user_id, UUID(str(arguments["booking_id"]))
        )
    else:
        raise ValueError("unsupported experiment")
    print("committed", flush=True)
    # 父进程在业务提交后、SDK尚未收到工具结果的窗口强制结束该自有子进程。
    await asyncio.Event().wait()


if __name__ == "__main__":
    payload = json.loads(sys.stdin.readline())
    with fixture_travel_calendar(), selector_runner() as runner:
        runner.run(execute(payload))
