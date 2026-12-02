"""真实 PostgreSQL 旅行会话夹具，以及与旅行条件匹配的测试证据。"""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import URL

from backend.domain.evidence import EvidenceKind, EvidenceRecord, evidence_conditions
from backend.domain.execution import RunContext
from backend.domain.travel_request import RequestPatch, TravelRequest
from backend.services.sessions import DemoLogin, SessionService
from backend.services.travel import TravelService
from tests.support.runner import selector_runner


@pytest.fixture
def travel_setup(postgres_url: URL) -> Iterator[tuple[asyncio.Runner, TravelService, RunContext]]:
    with selector_runner() as runner:
        sessions = SessionService(postgres_url, demo_enabled=True)
        identity = runner.run(sessions.create_demo_user(DemoLogin()))
        session = runner.run(sessions.new_session(identity.user_id))
        context = RunContext(identity.user_id, session.session_id)
        service = TravelService(sessions.database)
        try:
            runner.run(
                service.patch_request(
                    context,
                    RequestPatch.model_validate(
                        {
                            "expected_revision": 0,
                            "set": {
                                "city": "京都",
                                "adults": 2,
                                "child_ages": [],
                                "rooms": 1,
                                "hard_constraints": [
                                    "住宿：无要求",
                                    "房型：无要求",
                                    "床型：无要求",
                                ],
                                "start_date": "2026-11-03",
                                "end_date": "2026-11-05",
                            },
                        }
                    ),
                )
            )
            yield runner, service, context
        finally:
            runner.run(sessions.close())


def evidence(request: TravelRequest, kind: EvidenceKind = "hotel_offer") -> EvidenceRecord:
    now = datetime.now(UTC)
    return EvidenceRecord(
        entity_id="fixture:test",
        field_path="total",
        value="5000",
        kind=kind,
        request_revision=request.revision,
        conditions=evidence_conditions(request, kind),
        provider="test-fixture",
        source_ref="fixture:test",
        content_version="v1",
        retrieved_at=now,
        valid_until=now + timedelta(minutes=5),
        data_mode="fixture",
    )
