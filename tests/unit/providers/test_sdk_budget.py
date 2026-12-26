"""SDK 费用失败路径：新授权、UTC 当日、旧账本和崩溃占用不可混淆。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from backend.limits import Currency, ProbeError, price_for, settlement_price
from backend.providers.claude_agent.budget import GRANT, LIMITS, Budget
from backend.providers.claude_agent.budget import Entry as BudgetEntry

NOW = datetime(2026, 10, 3, 12, tzinfo=UTC)


def _write_old_attempt(path: Path) -> None:
    """旧探针账本格式；生产只读不写，故测试直接落盘。"""
    path.write_text(
        '{"kind": "attempt", "day": "2026-10-03", "currency": "CNY", "charge": "0.10"}\n',
        encoding="utf-8",
    )


@pytest.fixture
def bounded_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """原有限授权仍受保护；用户新授权不使有限上限实现失效。"""
    monkeypatch.setitem(LIMITS, "CNY", (Decimal(5), 100))


def test_old_spend_counts_for_daily_but_not_new_grant(tmp_path: Path) -> None:
    old = tmp_path / "old.jsonl"
    _write_old_attempt(old)
    budget = Budget(tmp_path / "new.jsonl", old, Decimal("0.15"))
    budget.reserve(Decimal("0.04"), NOW)
    with pytest.raises(ProbeError, match="今日"):
        budget.reserve(Decimal("0.02"), NOW)
    assert budget.totals() == (1, Decimal("0.04"))


def test_restart_and_next_day_do_not_reset_total_authorization(
    tmp_path: Path,
    bounded_grant: None,
) -> None:
    path = tmp_path / "new.jsonl"
    Budget(path, tmp_path / "old", Decimal(5)).reserve(Decimal(3), NOW)
    resumed = Budget(path, tmp_path / "old", Decimal(5))
    with pytest.raises(ProbeError, match="累计"):
        resumed.reserve(Decimal(3), NOW + timedelta(days=1))
    assert resumed.totals() == (1, Decimal(3))


def test_request_limit_is_not_model_turn_limit(tmp_path: Path, bounded_grant: None) -> None:
    budget = Budget(tmp_path / "new.jsonl", tmp_path / "old", Decimal(5))
    for _ in range(100):
        budget.reserve(Decimal("0.001"), NOW)
    with pytest.raises(ProbeError, match="累计"):
        budget.reserve(Decimal("0.001"), NOW)


def test_full_test_repeats_rejected_before_any_budget_reservation(
    tmp_path: Path,
    bounded_grant: None,
) -> None:
    budget = Budget(tmp_path / "new.jsonl", tmp_path / "old", Decimal(5))
    with pytest.raises(ProbeError, match="不足完整评测"):
        budget.check_minimum_requests(40 * 3)
    assert not budget.path.exists()
    budget.check_minimum_requests(100)
    budget.reserve(Decimal("0.001"), NOW)
    with pytest.raises(ProbeError, match="不足完整评测"):
        budget.check_minimum_requests(100)
    assert budget.totals() == (1, Decimal("0.001"))


@pytest.mark.parametrize("content", ["{", '{"charge_cny":"0"}', "\ufffd"])
def test_corrupt_ledger_refuses_to_reset(tmp_path: Path, content: str) -> None:
    path = tmp_path / "new.jsonl"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ProbeError, match="损坏"):
        Budget(path, tmp_path / "old", Decimal(5)).reserve(Decimal(1), NOW)
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("limit", [Decimal(0), Decimal(-1), Decimal("NaN")])
def test_invalid_daily_budget_never_reserves(tmp_path: Path, limit: Decimal) -> None:
    budget = Budget(tmp_path / "new.jsonl", tmp_path / "old", limit)
    with pytest.raises(ProbeError):
        budget.reserve(Decimal("0.01"), NOW)
    assert not budget.path.exists()


def test_settlement_releases_only_unused_money_not_request_count(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "new", tmp_path / "old", Decimal(5))
    request_id = budget.reserve(Decimal("2.12"), NOW)
    budget.settle(request_id, Decimal("0.002"))
    assert Budget(budget.path, budget.legacy, budget.daily).totals() == (1, Decimal("0.002"))
    with pytest.raises(ProbeError):
        budget.settle(request_id, Decimal("0.001"))


@pytest.mark.parametrize("amount", [Decimal("3"), Decimal("-1"), Decimal("NaN")])
def test_invalid_settlement_keeps_full_reservation(tmp_path: Path, amount: Decimal) -> None:
    budget = Budget(tmp_path / "new", tmp_path / "old", Decimal(5))
    request_id = budget.reserve(Decimal("2.12"), NOW)
    with pytest.raises(ProbeError):
        budget.settle(request_id, amount)
    assert budget.totals() == (1, Decimal("2.12"))


def test_daily_only_grant_preserves_history_and_allows_more_than_old_request_cap(
    tmp_path: Path,
) -> None:
    path, legacy = tmp_path / "current", tmp_path / "legacy"
    budget = Budget(path, legacy, Decimal(15))
    for _ in range(101):
        request_id = budget.reserve(Decimal("0.001"), NOW)
        budget.settle(request_id, Decimal("0.001"))
    before = path.read_bytes()
    resumed = Budget(path, legacy, Decimal(15))
    resumed.check_minimum_requests(120)
    assert resumed.totals() == (101, Decimal("0.101")) and path.read_bytes() == before
    resumed.reserve(Decimal(6), NOW + timedelta(days=1))
    assert resumed.totals() == (102, Decimal("6.101"))


def test_human_daily_ceiling_cannot_be_raised_by_configuration_or_restart(tmp_path: Path) -> None:
    path, legacy = tmp_path / "current", tmp_path / "legacy"
    _write_old_attempt(legacy)
    budget = Budget(path, legacy, Decimal(100))
    request_id = budget.reserve(Decimal("14.80"), NOW)
    before = path.read_bytes()
    with pytest.raises(ProbeError, match="今日"):
        Budget(path, legacy, Decimal(100)).reserve(Decimal("0.11"), NOW)
    assert path.read_bytes() == before
    budget.settle(request_id, Decimal("14.80"))
    budget.reserve(Decimal("0.10"), NOW)
    with pytest.raises(ProbeError, match="今日"):
        budget.reserve(Decimal("0.001"), NOW)
    budget.reserve(Decimal(15), NOW + timedelta(days=1))
    assert budget.totals() == (3, Decimal("29.90"))


def test_lower_configured_budget_and_usd_zero_grant_are_preserved(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "current", tmp_path / "legacy", Decimal(1))
    with pytest.raises(ProbeError, match="今日"):
        budget.reserve(Decimal("1.01"), NOW)
    usd = Budget(tmp_path / "usd", tmp_path / "legacy", Decimal(100), "USD")
    with pytest.raises(ProbeError, match="美元"):
        usd.reserve(Decimal("0.01"), NOW)
    assert not budget.path.exists() and not usd.path.exists()


@pytest.mark.parametrize("currency", ["CNY", "USD"])
def test_today_exception_keeps_disabled_budget_and_usd_blocked(
    tmp_path: Path, currency: Currency
) -> None:
    today = NOW + timedelta(days=1)
    budget = Budget(tmp_path / currency, tmp_path / "legacy", Decimal(0), currency)
    with pytest.raises(ProbeError):
        budget.reserve(Decimal(1), today)
    assert not budget.path.exists()


def test_unsettled_counts_full_reservation_settled_counts_usage(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "new", tmp_path / "old", Decimal(15))
    budget.reserve(Decimal("0.13"), NOW)
    settled = budget.reserve(Decimal("0.13"), NOW)
    budget.settle(settled, Decimal("0.04"))
    assert budget.totals() == (2, Decimal("0.17"))


def test_daily_limit_blocks_when_spent_plus_reservation_exceeds_15(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "new", tmp_path / "old", Decimal(15))
    budget.append(BudgetEntry(GRANT, "old-unsettled", "attempt", "2026-10-03", "13.866924", "CNY"))
    budget.reserve(Decimal("1.133076"), NOW)  # 15.000000 允许恰好等于上限
    with pytest.raises(ProbeError, match="今日原币种余额不足"):
        budget.reserve(Decimal("0.000001"), NOW)


def test_phase2_checks_review_line_and_caps_total_reservations(tmp_path: Path) -> None:
    from backend.limits import Settings
    from backend.providers.claude_agent.live import runtime_budget

    settings = Settings("fixture", "deepseek-flash", Decimal(15), Decimal(0))
    budget = runtime_budget(tmp_path, settings, phase2=True)
    budget.reserve(Decimal("209.99"), NOW)
    with pytest.raises(ProbeError, match="累计"):
        budget.reserve(Decimal("5.02"), NOW)
    budget.reserve(Decimal("0.01"), NOW)
    resumed = runtime_budget(tmp_path, settings, phase2=True)
    with pytest.raises(ProbeError, match="210 元"):
        resumed.check_authorization()
    assert resumed.totals() == (2, Decimal(210))
    assert runtime_budget(tmp_path, settings).totals() == (0, Decimal(0))


@pytest.mark.parametrize(
    ("day", "hour", "minute", "factor"),
    [
        (27, 0, 59, Decimal("0.5")),
        (27, 1, 0, Decimal(1)),
        (27, 4, 0, Decimal("0.5")),
        (27, 6, 0, Decimal(1)),
        (27, 10, 0, Decimal("0.5")),
        (28, 1, 0, Decimal("0.5")),
    ],
)
def test_deepseek_settlement_follows_beijing_time(
    day: int, hour: int, minute: int, factor: Decimal
) -> None:
    when = datetime(2026, 11, day, hour, minute, tzinfo=UTC)
    peak = price_for("deepseek-flash").usage_upper(500, 100, cached_inputs=200)
    actual = settlement_price("deepseek-flash", when).usage_upper(500, 100, cached_inputs=200)
    assert actual == peak * factor
    assert price_for("deepseek-flash").usage_upper(500, 100, cached_inputs=200) == peak


def test_phase2_reprices_only_settled_untimed_legacy_date_without_rewriting(
    tmp_path: Path,
) -> None:
    budget = Budget(tmp_path / "phase2", tmp_path / "legacy", Decimal(30), phase2=True)
    for reference, day, kind, charge in (
        ("friday", "2026-11-27", "attempt", "3"),
        ("friday", "2026-11-27", "settled", "2"),
        ("saturday", "2026-11-28", "attempt", "3"),
        ("saturday", "2026-11-28", "settled", "2"),
        ("unknown", "2026-11-28", "attempt", "3"),
    ):
        budget.append(BudgetEntry(GRANT, reference, kind, day, charge, "CNY"))
    requested = datetime(2026, 11, 28, 1, tzinfo=UTC)
    rid = budget.reserve(Decimal(3), requested)
    budget.settle(rid, Decimal(1))
    original = budget.path.read_bytes()
    assert budget.totals() == (4, Decimal(7))
    assert Budget(budget.path, budget.legacy, budget.daily).totals() == (4, Decimal(8))
    assert budget.path.read_bytes() == original
    assert [e.timestamp for e in budget.entries() if e.request_id == rid] == [
        requested.isoformat(),
        requested.isoformat(),
    ]


def test_foreground_and_memory_share_last_reservation_without_mixing_costs(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    budgets = [Budget(tmp_path / "ledger", tmp_path / "old", Decimal(1)) for _ in range(2)]
    ready = Barrier(2)

    def reserve(budget: Budget) -> str | None:
        ready.wait(timeout=3)
        try:
            return budget.reserve(Decimal("0.8"), NOW)
        except ProbeError as error:
            assert "今日原币种余额不足" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(reserve, budgets))
    assert ids.count(None) == 1
    for budget, request_id in zip(budgets, ids, strict=True):
        if request_id:
            budget.settle(request_id, Decimal("0.3"))
    assert [b.accounting() for b in budgets] == [
        (1, Decimal("0.3"), Decimal("0.3") if rid else Decimal(0)) for rid in ids
    ]


def test_historical_run_keeps_shared_charges_and_daily_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.providers.claude_agent.budget import HISTORY_BATCH, phase2_limits

    budget = Budget(tmp_path / "phase2", tmp_path / "legacy", Decimal("60"), phase2=True)
    budget.reserve(Decimal("210"), NOW - timedelta(days=1))
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "255")
    with pytest.raises(ProbeError, match="210 元"):
        budget.check_authorization()
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", HISTORY_BATCH)
    assert budget.daily_limit() == Decimal("60")
    assert phase2_limits() == (Decimal("251"), Decimal("255"))
    daily = Budget(budget.path, budget.legacy, Decimal("1"), phase2=True)
    with pytest.raises(ProbeError, match="今日"):
        daily.reserve(Decimal("2"), NOW)
    with pytest.raises(ProbeError, match="累计"):
        budget.reserve(Decimal("46"), NOW)
    budget.reserve(Decimal("41"), NOW)
    with pytest.raises(ProbeError, match="251 元"):
        budget.check_authorization()
    monkeypatch.delenv("TRAVEL_HISTORY_BATCH")
    assert budget.totals() == (2, Decimal("251"))
    assert phase2_limits() == (Decimal("210"), Decimal("215"))


def test_incremental_ledger_rechecks_prefix_and_preserves_reservations(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    first = Budget(path, tmp_path / "old", Decimal(5))
    other = Budget(path, tmp_path / "old", Decimal(5))
    rid = first.reserve(Decimal(2), NOW)
    assert first.totals() == (1, Decimal(2))
    first.entries().clear()
    other.settle(rid, Decimal("0.5"))
    assert first.accounting() == (1, Decimal("0.5"), Decimal("0.5"))
    # 同尺寸原位修改不能命中旧缓存。受损记录也不能污染下一次读。
    original = path.read_bytes()
    path.write_bytes(original.replace(b'"attempt"', b'"invalid"'))
    with pytest.raises(ProbeError):
        first.totals()
    path.write_bytes(original)
    assert first.totals() == (1, Decimal("0.5"))
    path.write_bytes(original + original.splitlines(keepends=True)[1])
    with pytest.raises(ProbeError):
        first.totals()


def test_verified_prefix_cannot_transfer_currency_or_request_ownership(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    other = tmp_path / "legacy"
    first = Budget(path, other, Decimal(3))
    request_id = first.reserve(Decimal("1"), NOW)
    assert first.totals() == (1, Decimal("1"))
    second = Budget(path, other, Decimal("0.9"))
    assert second.accounting() == (1, Decimal("1"), Decimal("0"))
    with pytest.raises(ProbeError):
        Budget(path, other, Decimal(3), "USD").entries()
    with pytest.raises(ProbeError):
        Budget(path, other, Decimal(3), local=True).entries()
    with pytest.raises(ProbeError):
        second.reserve(Decimal("0.1"), NOW)
    second.settle(request_id, Decimal("0.25"))
    assert first.accounting() == (1, Decimal("0.25"), Decimal("0.25"))
    assert second.accounting() == (1, Decimal("0.25"), Decimal("0"))
    damaged = path.read_bytes().replace(b'"settled"', b'"invalid"')
    path.write_bytes(damaged)
    with pytest.raises(ProbeError):
        Budget(path, other, Decimal(3)).entries()
