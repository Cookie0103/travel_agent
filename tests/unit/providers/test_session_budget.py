"""按实际请求参数核预占。开发小试绝不消耗之后留给复验的预算。"""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.limits import ProbeError, Settings
from backend.providers.claude_agent.budget import (
    CACHE_BATCH,
    CACHE_CAP,
    CACHE_START,
    LINK_BATCH,
    LINK_CAP,
    LINK_START,
    PARTY_CAP,
    PARTY_PILOT,
    PARTY_START,
    QUARTET_BATCH,
    QUARTET_CAP,
    QUARTET_START,
    Budget,
    phase2_limits,
)
from backend.providers.claude_agent.guard import Guard
from backend.providers.claude_agent.request import validate_request
from tests.support.model_bodies import request_body, response_body


@pytest.mark.parametrize(
    ("batch", "start", "cap", "limit"),
    [
        (CACHE_BATCH, CACHE_START, CACHE_CAP, 1),
        (PARTY_PILOT, PARTY_START, PARTY_CAP, 3),
        (QUARTET_BATCH, QUARTET_START, QUARTET_CAP, 3),
        (LINK_BATCH, LINK_START, LINK_CAP, 3),
    ],
)
def test_scoped_limit_cannot_borrow_unused_funds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    batch: str,
    start: Decimal,
    cap: Decimal,
    limit: int,
) -> None:
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", batch)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "310")
    assert phase2_limits()[1] == 215
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(cap))
    assert cap - start <= limit and cap <= 288
    b = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(60), phase2=True)
    # 历史累计分日写入，每天都保留真实限额。
    from datetime import timedelta

    now = datetime.now(UTC)
    for i in range(5):
        b.reserve(Decimal(50), now - timedelta(days=i + 1))
    b.reserve(start - 250, now - timedelta(days=6))
    b.reserve(cap - start, now)
    with pytest.raises(ProbeError):
        b.reserve(Decimal("0.00000001"), now)
    assert b.totals()[1] == cap


@pytest.mark.parametrize(
    ("batch", "cap"),
    [(PARTY_PILOT, PARTY_CAP), (QUARTET_BATCH, QUARTET_CAP), (LINK_BATCH, LINK_CAP)],
)
def test_real_outbound_output_matches_pilot_reservation_only_in_registered_eval(
    batch: str, cap: Decimal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", batch)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(cap))
    sent: list[bytes] = []

    def forward(body: bytes) -> tuple[int, bytes]:
        sent.append(body)
        return 200, response_body()

    raw = request_body()
    for phase2, cache, size in ((True, True, 32768), (False, True, 393216), (True, False, 32768)):
        b = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(60), phase2=phase2)
        g = Guard(
            Settings("offline", "deepseek-flash", Decimal(60), Decimal(0)),
            b,
            forward,
            model_output=True,
            cache_context=RunContext(uuid4()) if cache else None,
        )
        status, _ = g.accept("/v1/messages", "Bearer " + g.token, raw)
        assert status == 200 and json.loads(sent[-1])["max_tokens"] == size
        expected = validate_request(
            raw,
            "deepseek-flash",
            model_output=True,
            cache_context=g.cache_context,
            development_pilot=phase2,
        )
        assert Decimal(b.entries()[-2].charge) == expected.charge
        assert (expected.charge < 3) == (size == 32768)


@pytest.mark.parametrize(
    ("batch", "cap"),
    [(PARTY_PILOT, PARTY_CAP), (QUARTET_BATCH, QUARTET_CAP), (LINK_BATCH, LINK_CAP)],
)
def test_registered_memory_worker_also_reserves_the_smaller_actual_output(
    batch: str, cap: Decimal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", batch)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", str(cap))
    sent: list[int] = []

    def forward(body: bytes) -> tuple[int, bytes]:
        sent.append(json.loads(body)["max_tokens"])
        return 200, response_body()

    # 同一开发批次中的 memory judge 是 phase2，但不应有跨轮缓存身份。
    b = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(3), phase2=True)
    guard = Guard(
        Settings("offline", "deepseek-flash", Decimal(3), Decimal(0)),
        b,
        forward,
        model_output=True,
        temperature=0,
        allowed_tools=frozenset(),
    )
    status, _ = guard.accept("/v1/messages", "Bearer " + guard.token, request_body(tools=[]))
    assert status == 200 and sent == [32768]
    assert b.totals()[0] == 1 and Decimal(b.entries()[0].charge) < 3
