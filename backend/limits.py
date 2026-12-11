"""读取协议探针配置；在构造 SDK 之前拒绝缺密钥或非法预算。"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal

Currency = Literal["CNY", "USD"]
Provider = Literal["deepseek", "anthropic", "ollama"]
LOCAL_MODEL = "qwen3.8:27b-q4_K_M"
LOCAL_HOST = "127.0.0.1"
LOCAL_PORT = 11528


def response_buffer_bytes(output_tokens: int) -> int:
    """为输出预留流式 JSON 帧开销；控制异常响应占用，不用字节数代替 token 配额。"""
    return 1_048_576 + 512 * output_tokens


class ProbeError(RuntimeError):
    """仅携带预先定义的安全说明，不转发 SDK 原始异常。"""

    def __init__(self, code: str, reason: str) -> None:
        self.code = code
        super().__init__(f"{code}: {reason}")


class StallError(ProbeError):
    """上游在首字节期限内无任何响应头；按档位重试，不与HTTP重试叠加。"""

    def __init__(self, last_phase: str, waited_s: float) -> None:
        self.last_phase, self.waited_s = last_phase, waited_s
        super().__init__("timeout", "上游首字节期限已到，保留预占")


@dataclass(frozen=True)
class Settings:
    """本次探针的私有配置，密钥不参与 repr。"""

    api_key: str = field(repr=False)
    model: str
    cny_limit: Decimal
    usd_limit: Decimal
    provider: Provider = "deepseek"

    @property
    def currency(self) -> Currency:
        return "USD" if self.provider == "anthropic" else "CNY"

    @property
    def daily_limit(self) -> Decimal:
        return self.cny_limit if self.currency == "CNY" else self.usd_limit


@dataclass(frozen=True)
class Price:
    """每百万 token 的原币种单价，预占使用官方高峰价。"""

    input_per_million: Decimal
    output_per_million: Decimal
    output_limit: int
    input_limit: int = 1_048_576
    cache_write_multiplier: Decimal = Decimal(1)
    currency: Currency = "CNY"

    cache_read_per_million: Decimal | None = None

    def usage_upper(self, inputs: int, outputs: int, *, cached_inputs: int = 0) -> Decimal:
        if not 0 <= cached_inputs <= inputs or outputs < 0:
            raise ProbeError("provider_error", "响应中的 token 数无效")
        cached_price = (
            self.cache_read_per_million
            if self.cache_read_per_million is not None
            else self.input_per_million
        )
        return (
            (inputs - cached_inputs) * self.input_per_million
            + cached_inputs * cached_price
            + outputs * self.output_per_million
        ) / 1_000_000


def price_for(model: str) -> Price:
    """拒绝未知/映射模型名，避免换模型后仍套用原来的单价。"""
    prices = {
        LOCAL_MODEL: Price(Decimal(0), Decimal(0), 32_768, 32_768),
        # 2026-11-28 DeepSeek 官方人民币高峰价，保守覆盖空闲时段（半价）。
        # https://api-docs.deepseek.com/zh-cn/quick_start/pricing/
        "deepseek-flash": Price(
            Decimal("2"), Decimal("8"), 393_216, cache_read_per_million=Decimal("0.04")
        ),
        "deepseek-v4-pro": Price(
            Decimal("9"), Decimal("27"), 393_216, cache_read_per_million=Decimal("0.30")
        ),
        "claude-haiku-4-5-20251001": Price(
            Decimal("1"), Decimal("5"), 64_000, 200_000, Decimal(2), "USD"
        ),
        # 2026-10-14：高于100k输入的最高档；网关折扣不作为费用保护依据。
        "claude-haiku-5-5": Price(
            Decimal("0.50"), Decimal("2.50"), 128_000, 1_000_000, Decimal(2), "USD"
        ),
    }
    if model not in prices:
        raise ProbeError("validation", "DEEPSEEK_MODEL/ANTHROPIC_MODEL缺失或未配置对应计价规则")
    return prices[model]


def deepseek_peak_at(requested_at: datetime) -> bool:
    """北京时间工作日 09:00–12:00、14:00–18:00。"""
    if requested_at.utcoffset() is None:
        raise ProbeError("validation", "请求计费时间须包含时区")
    beijing = requested_at.astimezone(timezone(timedelta(hours=8)))
    return beijing.weekday() < 5 and (9 <= beijing.hour < 12 or 14 <= beijing.hour < 18)


def settlement_price(model: str, requested_at: datetime | None) -> Price:
    """以请求开始时刻结算，按北京时间的工作日与周末划分，不另算法定节假日。"""
    price = price_for(model)
    if requested_at is None or model not in {"deepseek-flash", "deepseek-v4-pro"}:
        return price
    if deepseek_peak_at(requested_at):
        return price
    return replace(
        price,
        input_per_million=price.input_per_million / 2,
        output_per_million=price.output_per_million / 2,
        cache_read_per_million=(
            price.cache_read_per_million / 2 if price.cache_read_per_million is not None else None
        ),
    )


def read_budget(value: str) -> Decimal:
    """金额只能是有限非负十进制数，不打印错误输入。"""
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ProbeError("validation", "预算缺失或不是有效数值") from None
    if not amount.is_finite() or amount < 0:
        raise ProbeError("validation", "预算必须是有限非负数")
    return amount


def load_settings(environment: Mapping[str, str]) -> Settings:
    """只允许从环境获取密钥；无关线路不影响 CNY 的计费归属。"""
    key = environment.get("DEEPSEEK_API_KEY", "").strip()
    if not key or key in {"你的真实密钥", "你的密钥"}:
        raise ProbeError("validation", "未配置 DeepSeek API Key")
    model = environment.get("DEEPSEEK_MODEL", "").strip()
    if not model.startswith("deepseek-"):
        raise ProbeError("validation", "DEEPSEEK_MODEL必须使用已配置的DeepSeek模型")
    price_for(model)
    cny = read_budget(environment.get("DAILY_BUDGET_CNY", ""))
    usd = read_budget(environment.get("DAILY_BUDGET_USD", "") or "0")
    if cny == 0:
        raise ProbeError("blocked", "人民币线路已禁用")
    return Settings(key, model, cny, usd)
