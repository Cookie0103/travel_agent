"""受控传输证明每次联网前计费、拒绝未知协议和无用量的半条响应。"""

import http.client
import json
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from backend.limits import LOCAL_MODEL, ProbeError, Settings, price_for
from backend.providers.claude_agent.budget import Budget
from backend.providers.claude_agent.guard import Guard, serve
from backend.providers.claude_agent.request import TOOL_NAME, validate_request
from backend.providers.claude_agent.response import cache_hit_rate
from tests.support.model_bodies import request_body, response_body
from tests.unit.providers.test_sdk_cli_offline import scripted_response


@pytest.mark.parametrize(
    "changes",
    [
        {"model": "claude-sonnet-5"},
        {"max_tokens": 393217},
        {"max_tokens": 0},
        {"max_tokens": True},
        {"stream": False},
        {"tools": [{"name": "Bash"}]},
        {"tools": []},
        {"messages": [{"role": "user", "content": [{"type": "image"}]}]},
        {"container": "server-execution"},
    ],
)
def test_guard_rejects_unbudgetable_request(changes: dict[str, object]) -> None:
    with pytest.raises(ProbeError):
        validate_request(request_body(**changes), "deepseek-flash")


@pytest.mark.parametrize(
    ("model", "maximum"),
    [
        ("deepseek-flash", 393_216),
        ("deepseek-v4-pro", 393_216),
        ("claude-haiku-4-5-20251001", 64_000),
        ("claude-haiku-5-5", 128_000),
        (LOCAL_MODEL, 32_768),
    ],
)
def test_sdk_output_budget_uses_model_capacity_on_wire_and_in_reservation(
    model: str, maximum: int
) -> None:
    request = validate_request(request_body(model=model, max_tokens=8192), model, model_output=True)
    assert request.max_output == json.loads(request.body)["max_tokens"] == maximum
    assert request.charge >= price_for(model).usage_upper(0, maximum)


def test_explicit_travel_tool_set_cannot_include_builtin_or_duplicate() -> None:
    names = frozenset({"mcp__travel__search_places", "mcp__travel__search_content"})
    valid = [{"name": name, "input_schema": {"type": "object"}} for name in names]
    assert validate_request(request_body(tools=valid), "deepseek-flash", names).charge > 0
    for invalid in ([valid[0], valid[0]], [valid[0], {"name": "Bash"}], [*valid, {"name": "Bash"}]):
        with pytest.raises(ProbeError):
            validate_request(request_body(tools=invalid), "deepseek-flash", names)


def test_native_output_budget_is_checked_before_network(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(1))
    guard = Guard(
        Settings("offline", "deepseek-flash", Decimal(1), Decimal(0)),
        budget,
        lambda _: pytest.fail("insufficient budget must stop before forwarding"),
        model_output=True,
    )
    assert guard.accept("/v1/messages", "Bearer " + guard.token, request_body())[0] == 400
    assert guard.stop_reason == "budget_limit" and budget.totals()[0] == 0


def test_network_failure_keeps_reservation_and_prevents_sdk_retry(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    calls = 0

    def failing(body: bytes) -> tuple[int, bytes]:
        nonlocal calls
        calls += 1
        assert budget.totals()[0] == 1
        raise OSError("secret must not be exposed")

    guard = Guard(Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)), budget, failing)
    for _ in range(2):
        status, content = guard.accept("/v1/messages", "Bearer " + guard.token, request_body())
        assert status == 400 and b"secret" not in content
    assert calls == 1 and budget.totals()[0] == 1


@pytest.mark.parametrize(
    "response", [response_body(model="other"), b"data: {}\n\n", response_body(usage={})]
)
def test_bad_upstream_stream_is_not_forwarded_as_success(tmp_path: Path, response: bytes) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: (200, response),
    )
    status, _ = guard.accept("/v1/messages", "Bearer " + guard.token, request_body())
    assert status == 400 and budget.totals()[0] == 1


def test_guard_forwards_success_and_caps_hidden_requests(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: (200, response_body()),
        max_attempts=2,
    )
    statuses = [
        guard.accept("/v1/messages?beta=true", "Bearer " + guard.token, request_body())[0]
        for _ in range(3)
    ]
    assert statuses == [200, 200, 400]
    assert budget.totals()[0] == 2
    assert len(guard.observations) == 2
    assert getattr(guard, "stop_reason", None) == "request_limit"


@pytest.mark.parametrize("allowed", [frozenset(), frozenset({TOOL_NAME})])
def test_forbidden_response_settles_once_and_blocks_followup(
    tmp_path: Path, allowed: frozenset[str]
) -> None:
    """R15：违规返回不能依赖 CLI 回调时序来阻止下一次付费请求。"""
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    body = request_body(tools=[{"name": name} for name in allowed])
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda data: scripted_response(data, tool_calls=(("Bash", {}),)),
        allowed_tools=allowed,
    )
    for _ in range(2):
        status, content = guard.accept("/v1/messages", "Bearer " + guard.token, body)
        assert status == 400 and b"Bash" not in content and b"secret" not in content
    assert guard.attempts == 1 and budget.totals()[0] == 1
    assert [entry.kind for entry in budget.entries()] == ["attempt", "settled"]
    assert budget.totals()[1] == Decimal(str(guard.observations[0]["usage_cost_upper"]))


@pytest.mark.parametrize("name", [None, "", 42])
def test_malformed_tool_name_keeps_reservation_and_stops_followup(
    tmp_path: Path, name: object
) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    body = request_body()
    status, content = scripted_response(body, tool_calls=((TOOL_NAME, {}),))
    malformed = content.replace(
        ('"name": ' + json.dumps(TOOL_NAME)).encode(),
        ('"name": ' + json.dumps(name)).encode(),
    )
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: (status, malformed),
    )
    for _ in range(2):
        assert guard.accept("/v1/messages", "Bearer " + guard.token, body)[0] == 400
    assert guard.attempts == 1
    assert [entry.kind for entry in budget.entries()] == ["attempt"]
    assert budget.totals()[1] == validate_request(body, "deepseek-flash").charge


def test_local_endpoint_and_token_checked_before_reserving(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: pytest.fail("must not forward"),
    )
    assert guard.accept("/v1/messages", "wrong-token", request_body())[0] == 400
    assert (
        guard.accept("/v1/messages/count_tokens", "Bearer " + guard.token, request_body())[0] == 400
    )
    assert budget.totals()[0] == 0


def _sized(model: str, max_tokens: int, size: int) -> bytes:
    return request_body(
        model=model, max_tokens=max_tokens, messages=[{"role": "user", "content": "行" * size}]
    )


@pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4-pro"])
@pytest.mark.parametrize("max_tokens", [1, 1024, 2048])
@pytest.mark.parametrize("size", [0, 1, 500, 8000, 20000])
def test_reservation_bounds_worst_case_charge(
    monkeypatch: pytest.MonkeyPatch, model: str, max_tokens: int, size: int
) -> None:
    """最坏用量：每个字节一个token（含转义后的多字节文本），输出打满max_tokens。"""
    monkeypatch.setenv("TRAVEL_PROFILE", "default")
    request = validate_request(_sized(model, max_tokens, size), model)
    price = price_for(model)
    worst = price.usage_upper(
        int(len(request.body) * price.cache_write_multiplier), request.max_output
    )
    assert request.charge >= worst
    assert request.charge < Decimal("1")  # 旧值>=9.4(v4-pro)


def test_typical_request_reserves_cents_not_whole_context() -> None:
    request = validate_request(_sized("deepseek-flash", 1024, 8000), "deepseek-flash")
    assert len(request.body) > 24000
    assert Decimal("0.05") < request.charge < Decimal("0.2")


def test_claude_reservation_bounds_cache_write_worst_case() -> None:
    model = "claude-haiku-4-5-20251001"
    request = validate_request(_sized(model, 1024, 15000), model)
    price = price_for(model)
    assert request.charge >= price.usage_upper(
        int(len(request.body) * price.cache_write_multiplier), 1024
    )


def test_context_byte_limit_is_bounded() -> None:
    with pytest.raises(ProbeError, match="上限"):
        validate_request(_sized("deepseek-flash", 1024, 131072), "deepseek-flash")


def test_large_deepseek_request_remains_budgeted_and_claude_limit_stays_small() -> None:
    body = request_body(messages=[{"role": "user", "content": "x" * 300000}])
    request = validate_request(body, "deepseek-flash")
    price = price_for("deepseek-flash")
    assert 128 * 1024 < len(request.body) < 512 * 1024
    assert request.charge >= price.usage_upper(len(request.body), request.max_output)
    claude = request_body(
        model="claude-haiku-4-5-20251001",
        messages=[{"role": "user", "content": "x" * (128 * 1024)}],
    )
    with pytest.raises(ProbeError, match="上限"):
        validate_request(claude, "claude-haiku-4-5-20251001")


def test_http_size_rejection_logs_declared_bytes_without_reading_or_charging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRAVEL_TRACE_FILE", str(log))
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: pytest.fail("oversized request must not forward"),
        run="test-run",
    )
    with serve(guard) as url:
        parsed = urlsplit(url)
        assert parsed.hostname is not None
        peer = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=3)
        try:
            peer.putrequest("POST", "/v1/messages")
            peer.putheader("Content-Length", str(512 * 1024 + 1))
            peer.putheader("Authorization", "Bearer " + guard.token)
            peer.endheaders()  # 不发送正文，证明在读入大请求前拒绝。
            response = peer.getresponse()
            assert response.status == 400
            response.read()
        finally:
            peer.close()
    rows = [
        json.loads(line.removeprefix("TRACE "))
        for line in log.read_text(encoding="utf-8").splitlines()
    ]
    rejected = next(row for row in rows if row["ev"] == "model_req_rejected")
    assert rejected["reason"] == "request_too_large"
    assert rejected["req_bytes"] == 524289 and rejected["limit_bytes"] == 524288
    assert rejected["size_source"] == "content_length"
    assert budget.totals()[0] == guard.attempts == 0
    assert getattr(guard, "stop_reason", None) == "request_too_large"
    assert guard.token not in log.read_text(encoding="utf-8") and "secret" not in log.read_text(
        encoding="utf-8"
    )


def test_normalized_overflow_logs_measured_size_without_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRAVEL_TRACE_FILE", str(log))
    data = json.loads(request_body())
    data["messages"][0]["content"] = "private-sentinel"
    compact = json.dumps(data, separators=(",", ":")).encode()
    data["messages"][0]["content"] += "x" * (512 * 1024 - len(compact))
    body = json.dumps(data, separators=(",", ":")).encode()
    assert len(body) == 512 * 1024
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: pytest.fail("normalized oversized request must not forward"),
    )
    assert guard.accept("/v1/messages", "Bearer " + guard.token, body)[0] == 400
    rows = [
        json.loads(line.removeprefix("TRACE "))
        for line in log.read_text(encoding="utf-8").splitlines()
    ]
    rejected = next(row for row in rows if row["ev"] == "model_req_rejected")
    assert rejected["phase"] == "normalized" and rejected["req_bytes"] > 524288
    assert rejected["size_source"] == "serialized_bytes" and rejected["limit_bytes"] == 524288
    assert budget.totals()[0] == guard.attempts == 0
    assert "private-sentinel" not in log.read_text(encoding="utf-8")


def test_success_logs_both_request_sizes_and_limit_without_private_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRAVEL_TRACE_FILE", str(log))
    body = request_body(messages=[{"role": "user", "content": "private-sentinel：旅行"}])
    forwarded: list[bytes] = []

    def forward(data: bytes) -> tuple[int, bytes]:
        forwarded.append(data)
        return 200, response_body()

    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5)),
        forward,
    )
    assert guard.accept("/v1/messages", "Bearer " + guard.token, body)[0] == 200
    logged = log.read_text(encoding="utf-8")
    rows = [json.loads(line.removeprefix("TRACE ")) for line in logged.splitlines()]
    received = next(row for row in rows if row["ev"] == "model_req_received")
    sent = next(row for row in rows if row["ev"] == "model_req_start")
    assert received["req_bytes"] == sent["raw_bytes"] == len(body)
    assert sent["req_bytes"] == len(forwarded[0]) and sent["limit_bytes"] == 524288
    assert "private-sentinel" not in logged and guard.token not in logged
    ended = next(row for row in rows if row["ev"] == "model_req_end")
    observed = guard.observations[0]
    assert ended["cache_read_input_tokens"] == observed["cache_read_input_tokens"]
    assert ended["cache_hit_rate"] == cache_hit_rate(observed)


def test_upstream_http_error_records_status_only_and_never_leaks_body(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5))
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: (402, b'{"error":"secret-upstream-body sk-live"}'),
    )
    status, content = guard.accept("/v1/messages", "Bearer " + guard.token, request_body())
    assert status == 400 and guard.upstream_status == 402
    assert guard.failures == ["provider_error"] and budget.totals()[0] == 1
    assert b"secret-upstream-body" not in content and b"sk-live" not in content


def test_human_guard_stops_before_twenty_fifth_request_or_reservation(tmp_path: Path) -> None:
    from backend.profile import HUMAN

    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        Budget(tmp_path / "ledger", tmp_path / "old", Decimal(5)),
        lambda _: (200, response_body()),
        max_attempts=HUMAN.max_attempts,
    )
    for _ in range(24):
        assert guard.accept("/v1/messages", "Bearer " + guard.token, request_body())[0] == 200
    assert guard.attempts == 24
    before = guard.budget.totals()
    assert guard.accept("/v1/messages", "Bearer " + guard.token, request_body())[0] == 400
    assert guard.attempts == 24 and guard.stop_reason == "request_limit"
    assert guard.budget.totals() == before


@pytest.mark.parametrize("first_reason", ["request_limit", "budget_limit"])
def test_size_rejection_preserves_first_stop_reason_and_still_logs_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_reason: str
) -> None:
    log = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRAVEL_TRACE_FILE", str(log))
    monkeypatch.setenv("TRAVEL_PROFILE", "relaxed")
    budget = Budget(
        tmp_path / "ledger",
        tmp_path / "old",
        Decimal(0) if first_reason == "budget_limit" else Decimal(5),
    )
    guard = Guard(
        Settings("secret", "deepseek-flash", Decimal(5), Decimal(0)),
        budget,
        lambda _: pytest.fail("stopped request must not forward"),
        max_attempts=0 if first_reason == "request_limit" else 2,
    )
    assert guard.accept("/v1/messages", "Bearer " + guard.token, request_body())[0] == 400
    assert guard.stop_reason == first_reason
    huge = request_body(messages=[{"role": "user", "content": "x" * (512 * 1024)}])
    assert guard.accept("/v1/messages", "Bearer " + guard.token, huge)[0] == 400
    assert guard.stop_reason == first_reason
    rows = [
        json.loads(line.removeprefix("TRACE "))
        for line in log.read_text(encoding="utf-8").splitlines()
    ]
    rejection = next(row for row in rows if row["ev"] == "model_req_rejected")
    assert rejection["reason"] == "request_too_large"
    assert rejection["req_bytes"] == len(huge) and rejection["limit_bytes"] == 524288
    assert budget.totals()[0] == guard.attempts == 0


def test_long_itinerary_uses_bounded_transport_not_legacy_probe_cap() -> None:
    from backend.providers.claude_agent.request import request_byte_limit

    model = "deepseek-flash"
    body = request_body(messages=[{"role": "user", "content": "行程" * 100_000}])
    request = validate_request(body, model, model_output=True)
    assert request.max_output == price_for(model).output_limit
    assert len(request.body) > 512 * 1024
    price = price_for(model)
    assert request.charge == price.usage_upper(
        len(request.body) * 5 // 4 + 1024, request.max_output
    )
    with pytest.raises(ProbeError, match="上限"):
        validate_request(
            b"x" * (request_byte_limit(model, model_output=True) + 1), model, model_output=True
        )
