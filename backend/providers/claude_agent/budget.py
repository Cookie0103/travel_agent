"""SDK 联网前持久预占，完整 usage 后结算；未知费用保留全部预占。"""

import json
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from backend.limits import Currency, ProbeError, read_budget
from backend.profile import current
from backend.providers.claude_agent.ledger import Ledger, append_line, exclusive
from backend.trace_log import trace

GRANT = "2026-10-03-travel-autonomous"
# 用户新授权只限制每日15CNY；None表示没有累计上限，不用伪造大数。
DAILY_CNY_AUTHORIZATION = Decimal("15.00")
PHASE2_REVIEW_AT = Decimal("210")
PHASE2_CNY_LIMIT = Decimal("215")
# P-335 只在本轮历史对照的专用进程启用，沿用共享账本、每日额度和逐请求预占。
HISTORY_BATCH = "history36-4a432d0-e0bee5e"
TRIANGLE_BATCH = "triangle18-373df69-v1"
MONTHLY_BATCH = "monthly12-373df69-v1"
RELIABILITY_BATCH = "monthly18-373df69-reliability-v1"
FOLLOWUP_BATCH = "monthly12-373df69-handoff-v1"


CACHE_BATCH = "cache-proof-1226"
CACHE_START = Decimal("276.44387040")
CACHE_CAP = min(CACHE_START + 1, Decimal("288"))


QUARTET_BATCH = "session-v1-quartet-development"
QUARTET_START = Decimal("278.39722436")
QUARTET_CAP = QUARTET_START + 3


def quartet_pilot() -> bool:
    return os.environ.get("TRAVEL_HISTORY_BATCH") == QUARTET_BATCH and os.environ.get(
        "TRAVEL_PHASE2_LEDGER_CAP_CNY"
    ) == str(QUARTET_CAP)


LINK_BATCH = "session-v1-link-development"
LINK_START = Decimal("280.76191024")
LINK_CAP = LINK_START + Decimal("2.8")


def link_pilot() -> bool:
    return os.environ.get("TRAVEL_HISTORY_BATCH") == LINK_BATCH and os.environ.get(
        "TRAVEL_PHASE2_LEDGER_CAP_CNY"
    ) == str(LINK_CAP)


PARTY_PILOT = "session-v1-party-development"
PARTY_START = Decimal("276.46469408")
PARTY_CAP = min(PARTY_START + 3, Decimal("288"))


def party_pilot() -> bool:
    return os.environ.get("TRAVEL_HISTORY_BATCH") == PARTY_PILOT and os.environ.get(
        "TRAVEL_PHASE2_LEDGER_CAP_CNY"
    ) == str(PARTY_CAP)


SAMPLE_BATCH = "p359-development-8"
SAMPLE_START = Decimal("282.53372884")
SAMPLE_CAP = SAMPLE_START + Decimal("2")
# 8 个独立来源已采完。即使再设置原批次环境变量也不能复用剩余额度。
SAMPLE_RETIRED = True


def development_sample() -> bool:
    if SAMPLE_RETIRED:
        return False
    return os.environ.get("TRAVEL_HISTORY_BATCH") == SAMPLE_BATCH and os.environ.get(
        "TRAVEL_PHASE2_LEDGER_CAP_CNY"
    ) == str(SAMPLE_CAP)


REGRESSION_BATCH = "p365-return12-once"
REGRESSION_START = Decimal("283.13670176")
REGRESSION_CAP = REGRESSION_START + Decimal("6")
REGRESSION_RETIRED = True


def regression_pilot() -> bool:
    return (
        not REGRESSION_RETIRED
        and os.environ.get("TRAVEL_HISTORY_BATCH") == REGRESSION_BATCH
        and os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY") == str(REGRESSION_CAP)
    )


def phase2_limits() -> tuple[Decimal, Decimal]:
    if regression_pilot():
        return REGRESSION_CAP, REGRESSION_CAP
    if development_sample():
        return SAMPLE_CAP, SAMPLE_CAP
    if link_pilot():
        return LINK_CAP, LINK_CAP
    if quartet_pilot():
        return QUARTET_CAP, QUARTET_CAP
    if party_pilot():
        return PARTY_CAP, PARTY_CAP
    if os.environ.get("TRAVEL_HISTORY_BATCH") == CACHE_BATCH and os.environ.get(
        "TRAVEL_PHASE2_LEDGER_CAP_CNY"
    ) == str(CACHE_CAP):
        return CACHE_CAP, CACHE_CAP
    if (
        os.environ.get("TRAVEL_HISTORY_BATCH") == HISTORY_BATCH
        and os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY") == "255"
    ):
        return Decimal("251"), Decimal("255")
    if (
        os.environ.get("TRAVEL_HISTORY_BATCH") in {TRIANGLE_BATCH, MONTHLY_BATCH}
        and os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY") == "263"
    ):
        return Decimal("259"), Decimal("263")
    if (
        os.environ.get("TRAVEL_HISTORY_BATCH") == FOLLOWUP_BATCH
        and os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY") == "273"
    ):
        return Decimal("269"), Decimal("273")
    if (
        os.environ.get("TRAVEL_HISTORY_BATCH") == RELIABILITY_BATCH
        and os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY") == "292"
    ):
        return Decimal("290"), Decimal("292")
    return PHASE2_REVIEW_AT, PHASE2_CNY_LIMIT


_PHASE2_LEGACY_OFF_PEAK_DAY = "2026-11-28"
LIMITS: dict[Currency, tuple[Decimal | None, int | None]] = {
    "CNY": (None, None),
    "USD": (Decimal(0), 0),
}


class Phase2ReviewRequired(ProbeError):
    """阶段账本已到复核线，保留累计便于续跑和报告。"""

    def __init__(self, cumulative: Decimal) -> None:
        self.cumulative = cumulative
        super().__init__(
            "blocked",
            f"第二阶段 DeepSeek 账本累计 {cumulative} 元，达到 {phase2_limits()[0]} 元复核线",
        )


def authorization_limits(
    currency: Currency, environment: Mapping[str, str] = os.environ
) -> tuple[Decimal | None, int | None]:
    """2026-10-14用户授权线上Claude；独立开关默认关，密钥/日预算不授予权限。"""
    if currency == "USD" and environment.get("ANTHROPIC_LIVE_ENABLED") == "1":
        return None, None  # 按用户设置的美元日上限控制；每轮HTTP仍有上限
    return LIMITS[currency]


def check_authorization(currency: Currency, environment: Mapping[str, str] = os.environ) -> None:
    amount, count = authorization_limits(currency, environment)
    if (amount is not None and amount <= 0) or (count is not None and count <= 0):
        raise ProbeError("blocked", "美元累计金额和次数授权均为0；日预算不能授予调用权限")


@dataclass(frozen=True)
class Entry:
    """每个请求预占一行、至多结算一行。时间戳分别记录预占和上游请求开始。"""

    grant: str
    request_id: str
    kind: str
    day: str
    charge: str
    currency: Currency
    timestamp: str | None = None


@dataclass(frozen=True)
class _Prefix:
    source: tuple[Path, Currency, bool, bool]
    data: bytes
    entries: tuple[Entry, ...]


# 进程仅持有最近一份不可变快照。并发读者只获取完整引用，不能共享请求所有权或余额。
_last_prefix: _Prefix | None = None


class Budget:
    """前后台共用账本。检查余额与写入预占在同一个短文件锁内完成。"""

    def __init__(
        self,
        path: Path,
        legacy: Path,
        daily: Decimal,
        currency: Currency = "CNY",
        *,
        phase2: bool = False,
        local: bool = False,
    ) -> None:
        self.path, self.legacy, self.daily = path, legacy, daily
        self.currency = currency
        self.accounting_lock = path.with_suffix(".accounting.lock")
        self.request_ids: set[str] = set()
        self.phase2 = phase2
        self.local = local

    def check_authorization(self) -> None:
        if self.local:
            return
        check_authorization(self.currency)
        if self.phase2 and (cumulative := self.totals()[1]) >= phase2_limits()[0]:
            raise Phase2ReviewRequired(cumulative)

    def daily_limit(self) -> Decimal | None:
        """None仅表示获准日期无日限；零配置仍在预占前拒绝。"""
        if self.phase2:
            return self.daily if "TRAVEL_PHASE2_LEDGER_CAP_CNY" in os.environ else None
        if self.currency == "CNY":
            if not current().daily_cny_cap:  # HUMAN档：以供应商账户余额为准，不设每日上限
                return None
            return min(self.daily, DAILY_CNY_AUTHORIZATION)
        return self.daily

    def check_minimum_requests(self, minimum: int) -> None:
        """只做必要条件预检；实际费用/辅助调用仍逐HTTP预占，不承诺整集足够。"""
        if type(minimum) is not int or minimum < 1:
            raise ProbeError("validation", "计划请求数必须为正整数")
        self.check_authorization()
        used, _ = self.totals()
        limit = authorization_limits(self.currency)[1]
        if limit is not None and used + minimum > limit:
            raise ProbeError("blocked", "即使每案例只请求一次，累计授权也不足完整评测")

    def entries(self) -> list[Entry]:
        return self._read_verified()[0]

    def _read_verified(self) -> tuple[list[Entry], dict[str, tuple[str, Decimal]]]:
        global _last_prefix
        entries: list[Entry] = []
        try:
            # 持锁路径每次都从磁盘核对全部字节。只复用同来源且逐字节相同前缀的解析结果，
            # 跨进程追加、截断、同长度改写以及重复结算均须重新核验。
            data = self.path.read_bytes() if self.path.exists() else b""
            offset = 0
            source = (self.path.absolute(), self.currency, self.local, self.phase2)
            previous = _last_prefix
            if previous and previous.source == source and data.startswith(previous.data):
                entries.extend(previous.entries)
                offset = len(previous.data)
            for line in data[offset:].decode("utf-8").splitlines():
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError
                # 旧人民币账本只在读取边界归一化，绝不重写、重置或解释成美元。
                if set(record) - {"timestamp"} == {
                    "grant",
                    "request_id",
                    "kind",
                    "day",
                    "charge_cny",
                }:
                    record = {**record, "charge": record["charge_cny"], "currency": "CNY"}
                    del record["charge_cny"]
                if set(record) - {"timestamp"} != set(Entry.__dataclass_fields__) - {"timestamp"}:
                    raise ValueError
                if not all(isinstance(v, str) for v in record.values()):
                    raise ValueError
                entry = Entry(**record)
                if (
                    entry.grant != GRANT
                    or entry.kind not in {"attempt", "settled"}
                    or entry.currency != self.currency
                ):
                    raise ValueError
                if not entry.request_id or read_budget(entry.charge) < 0:
                    raise ValueError
                datetime.strptime(entry.day, "%Y-%m-%d")
                if entry.timestamp is not None:
                    stamp = datetime.fromisoformat(entry.timestamp)
                    if (
                        stamp.utcoffset() is None
                        or entry.kind == "attempt"
                        and stamp.astimezone(UTC).date().isoformat() != entry.day
                    ):
                        raise ValueError
                entries.append(entry)
            charges = _charges(entries, local=self.local, phase2=self.phase2)
            if offset != len(data) and data.endswith(b"\n"):
                _last_prefix = _Prefix(source, data, tuple(entries))
        except (ValueError, TypeError, ProbeError, UnicodeError):
            raise ProbeError("blocked", "SDK 费用账本损坏；禁止清空重跑") from None
        return entries, charges

    def append(self, entry: Entry) -> None:
        raw = asdict(entry)
        if entry.timestamp is None:
            raw.pop("timestamp")
        if entry.currency == "CNY":
            raw["charge_cny"] = raw.pop("charge")
            del raw["currency"]
        append_line(self.path, raw)

    def reserve(self, amount: Decimal, now: datetime, run: object = None) -> str:
        with exclusive(self.accounting_lock, wait=True):
            request_id = self._reserve(amount, now, run)
            self.request_ids.add(request_id)
            return request_id

    def _reserve(self, amount: Decimal, now: datetime, run: object) -> str:
        # 调用者持有账本锁，阶段总额同样在锁内核对。
        if not self.local:
            check_authorization(self.currency)
        entries, charges = self._read_verified()
        if now.utcoffset() is None:
            raise ProbeError("validation", "请求计费时间须包含时区")
        utc = now.astimezone(UTC)
        day = utc.date().isoformat()
        timestamp = utc.isoformat()
        if self.local:
            if amount != 0:
                raise ProbeError("blocked", "本地评测的请求费用必须为零")
            request_id = str(uuid4())
            self.append(Entry(GRANT, request_id, "attempt", day, "0", self.currency, timestamp))
            return request_id
        total = sum((value for _, value in charges.values()), Decimal(0))
        if self.phase2 and total >= phase2_limits()[0]:
            raise Phase2ReviewRequired(total)
        daily = sum((v for d, v in charges.values() if d == day), Decimal(0))
        daily += sum(
            (
                Decimal(e.charge)
                for e in Ledger(self.legacy).entries()
                if e.day == day and e.currency == self.currency
            ),
            Decimal(0),
        )
        capped = not self.phase2 and (self.currency != "CNY" or current().daily_cny_cap)
        daily_limit = self.daily_limit() if self.daily.is_finite() else None
        settled = {e.request_id for e in entries if e.kind == "settled"}
        numbers = {  # 仅数字/日期，供TRACE判断是哪个额度触发
            "day": day,
            "daily_spent": str(daily),
            "request_amount": str(amount),
            "daily_limit": None if daily_limit is None else str(daily_limit),
            "daily_cap": daily_limit is not None,
            "entries_today": sum(1 for d, _ in charges.values() if d == day),
            "unsettled_today": sum(
                1 for rid, (d, _) in charges.items() if d == day and rid not in settled
            ),
            "currency": self.currency,
        }
        if (
            not amount.is_finite()
            or amount <= 0
            or ((capped or self.phase2) and (not self.daily.is_finite() or self.daily <= 0))
        ):
            trace("budget_block", run, cause="invalid", **numbers)
            raise ProbeError("blocked", "日预算非法或已禁用")
        total_limit, request_limit = authorization_limits(self.currency)
        if self.phase2:
            ceiling_limit = phase2_limits()[1]
            total_limit = (
                min(total_limit, ceiling_limit) if total_limit is not None else ceiling_limit
            )
            if (ceiling := os.environ.get("TRAVEL_PHASE2_LEDGER_CAP_CNY")) is not None:
                total_limit = min(total_limit, read_budget(ceiling))
        if (request_limit is not None and len(charges) >= request_limit) or (
            total_limit is not None and total + amount > total_limit
        ):
            trace("budget_block", run, cause="cumulative", **numbers)
            raise ProbeError("blocked", "已达用户累计调用授权上限")
        if daily_limit is not None and daily + amount > daily_limit:
            trace("budget_block", run, cause="daily", **numbers)
            raise ProbeError("blocked", "今日原币种余额不足")
        request_id = str(uuid4())
        # 不变量：先 fsync 才联网；没有结算记录的尝试始终按全部预占计费。
        self.append(Entry(GRANT, request_id, "attempt", day, str(amount), self.currency, timestamp))
        trace(
            "budget_reserved",
            run,
            **{**numbers, "daily_spent": str(daily + amount)},
        )
        return request_id

    def settle(
        self, request_id: str, amount: Decimal, *, requested_at: datetime | None = None
    ) -> None:
        with exclusive(self.accounting_lock, wait=True):
            self._settle(request_id, amount, requested_at)

    def _settle(self, request_id: str, amount: Decimal, requested_at: datetime | None) -> None:
        entries = self.entries()
        attempt = next((e for e in entries if e.request_id == request_id), None)
        if attempt is None:
            raise ProbeError("blocked", "结算必须对应已预占的请求")
        if requested_at is not None and requested_at.utcoffset() is None:
            raise ProbeError("validation", "请求计费时间须包含时区")
        timestamp = requested_at.astimezone(UTC).isoformat() if requested_at else attempt.timestamp
        candidate = Entry(
            GRANT, request_id, "settled", attempt.day, str(amount), self.currency, timestamp
        )
        _charges([*entries, candidate], local=self.local, phase2=self.phase2)
        self.append(candidate)

    def totals(self) -> tuple[int, Decimal]:
        count, total, _ = self.accounting()
        return count, total

    def accounting(self) -> tuple[int, Decimal, Decimal]:
        with exclusive(self.accounting_lock, wait=True):
            _, charges = self._read_verified()
        total = sum((v for _, v in charges.values()), Decimal(0))
        own = sum((charges[key][1] for key in self.request_ids), Decimal(0))
        return len(charges), total, own


def _charges(
    entries: list[Entry], *, local: bool = False, phase2: bool = False
) -> dict[str, tuple[str, Decimal]]:
    charges: dict[str, tuple[str, Decimal]] = {}
    timestamps: dict[str, str | None] = {}
    settled: set[str] = set()
    for entry in entries:
        amount = read_budget(entry.charge)
        previous = charges.get(entry.request_id)
        if entry.kind == "attempt":
            if previous is not None or (amount != 0 if local else amount <= 0):
                raise ProbeError("blocked", "重复或非法预占")
            timestamps[entry.request_id] = entry.timestamp
        elif (
            previous is None
            or entry.request_id in settled
            or entry.day != previous[0]
            or (entry.timestamp is None) != (timestamps[entry.request_id] is None)
            or entry.timestamp is not None
            and (reserved := timestamps[entry.request_id]) is not None
            and datetime.fromisoformat(entry.timestamp) < datetime.fromisoformat(reserved)
            or amount > previous[1]
        ):
            raise ProbeError("blocked", "无效或重复结算")
        else:
            settled.add(entry.request_id)
            # 历史阶段记录只存 UTC 日期。按 H4 的既定口径重算 11-28 的已结算项。
            # 日期桶无法恢复单条北京时间，其他日期与未结算的保守预占保留原金额。
            if phase2 and entry.timestamp is None and entry.day == _PHASE2_LEGACY_OFF_PEAK_DAY:
                amount /= 2
        charges[entry.request_id] = entry.day, amount
    return charges
