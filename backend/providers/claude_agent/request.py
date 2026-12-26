"""验证 SDK 出站 JSON 的可计费范围；守卫不猜测未知功能的费用。"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from backend.domain.execution import RunContext
from backend.limits import LOCAL_MODEL, ProbeError, price_for

MAX_BYTES = 128 * 1024
DEEPSEEK_MAX_BYTES = 512 * 1024
TOOL_NAME = "mcp__probe__echo"
_CLI_DATE = re.compile(r"(?m)^Today's date is (?:now )?\d{4}-\d{2}-\d{2}\.$")
# 预占输入token上界 = 请求体UTF-8字节数 * 5/4 + 固定开销。任何分词器每token至少1字节，
# 转义后的多字节JSON文本字节数仍不小于token数；x1.25与固定1024覆盖上游把tools/system
# 渲染进聊天模板时额外增加的文本。DeepSeek思考已被强制关闭且max_tokens含思考token。
INPUT_MARGIN_NUM, INPUT_MARGIN_DEN, INPUT_OVERHEAD_TOKENS = 5, 4, 1024


def request_byte_limit(model: str, *, model_output: bool = False) -> int:
    """完整规划按模型的输入规模设置传输保护，旧协议探针仍使用原始字节边界。"""
    if model_output:
        # 这是 JSON 的内存上限，不能当作分词结果；实际窗口仍由模型和 SDK 决定。
        return max(MAX_BYTES, price_for(model).input_limit * 4)
    return DEEPSEEK_MAX_BYTES if model.startswith("deepseek-") else MAX_BYTES


class RequestTooLarge(ProbeError):
    """携带可安全记录的大小，区分 SDK 原请求与协议规范化后的请求。"""

    def __init__(self, size: int, limit: int, phase: Literal["ingress", "normalized"]) -> None:
        self.size, self.limit, self.phase = size, limit, phase
        super().__init__("blocked", f"SDK 请求超过本地字节上限（{size} > {limit}）")


@dataclass(frozen=True)
class Request:
    """只保留已验证的转发字节和预占金额。"""

    body: bytes
    charge: Decimal
    max_output: int
    temperature: Literal[0] | None = None


def validate_request(
    body: bytes,
    model: str,
    allowed_tools: frozenset[str] = frozenset({TOOL_NAME}),
    *,
    temperature: Literal[0] | None = None,
    evaluation_today: date | None = None,
    model_output: bool = False,
    cache_context: RunContext | None = None,
    development_pilot: bool = False,
) -> Request:
    limit = request_byte_limit(model, model_output=model_output)
    if len(body) > limit:
        raise RequestTooLarge(len(body), limit, "ingress")
    try:
        raw: object = json.loads(body)
    except (ValueError, UnicodeError):
        raise ProbeError("validation", "SDK 请求不是有效 JSON") from None
    if not isinstance(raw, dict) or raw.get("model") != model:
        raise ProbeError("blocked", "SDK 尝试使用未授权模型")
    allowed = {
        "model",
        "max_tokens",
        "messages",
        "system",
        "tools",
        "tool_choice",
        "stream",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
        "metadata",
        "thinking",
        "output_config",
        "context_management",
    }
    if set(raw) - allowed:
        raise ProbeError("blocked", "SDK 请求含尚未验证的协议功能")
    output = raw.get("max_tokens")
    price = price_for(model)
    if type(output) is not int or output < 1:
        raise ProbeError("blocked", "SDK 请求需要正整数 max_tokens")
    if model_output:
        # Messages 必须指定 max_tokens。CLI 对第三方模型的默认值不代表其能力。
        output = price.output_limit
        # 开发消融的总额只有三元，两臂同样限制实际出站输出。完整上下文和产品档位不变。
        if development_pilot and model == "deepseek-flash":
            output = min(output, 32_768)
        raw["max_tokens"] = output
    elif output > price.output_limit:
        raise ProbeError("blocked", "请求的输出长度超过模型能力")
    if raw.get("stream") is not True:
        raise ProbeError("validation", "接入实验仅接受流式 Messages")
    tools = raw.get("tools", [])
    if not isinstance(tools, list) or len(tools) != len(allowed_tools):
        raise ProbeError("blocked", "SDK 工具集合与本轮允许集合不一致")
    names = [item.get("name") for item in tools if isinstance(item, dict)]
    if not all(isinstance(name, str) for name in names) or set(names) != allowed_tools:
        raise ProbeError("blocked", "SDK 试图使用未授权工具")
    _check_blocks(raw)
    if evaluation_today is not None:
        _normalize_evaluation_date(raw, evaluation_today)
    if model == "claude-haiku-5-5":
        _normalize_haiku(raw)
    if temperature is not None:
        if (
            type(temperature) is not int
            or temperature != 0
            or not model.startswith("deepseek-")
            or allowed_tools
            or ("thinking" in raw and raw["thinking"] != {"type": "disabled"})
            or any(raw.get(key) is not None for key in ("top_p", "top_k"))
        ):
            raise ProbeError("blocked", "固定温度评审只支持无工具且关闭思考的DeepSeek")
        raw["temperature"] = 0
    if model == LOCAL_MODEL:
        raw["thinking"] = {"type": "disabled"}
        raw.pop("output_config", None)
        raw.pop("context_management", None)
    if model.startswith("deepseek-"):
        if cache_context is not None:
            metadata = raw.setdefault("metadata", {})
            if not isinstance(metadata, dict):
                raise ProbeError("validation", "评测缓存元数据必须为对象")
            # DeepSeek 按 user_id 隔离 KV。只用服务端签发的两个 UUID，忽略逐轮变化的 CLI 身份。
            metadata["user_id"] = hashlib.sha256(
                b"travel-v3-session\0"
                + cache_context.user_id.bytes
                + cache_context.session_id.bytes
            ).hexdigest()
        # CLI对未知模型省略disabled且仍传high；落实SDK已选择的非思考模式。
        if "thinking" in raw and raw["thinking"] != {"type": "disabled"}:
            raise ProbeError("blocked", "DeepSeek接入仅允许已配置的非思考模式")
        raw["thinking"] = {"type": "disabled"}
        config = raw.get("output_config")
        if config is not None:
            if not isinstance(config, dict):
                raise ProbeError("validation", "输出配置必须为对象")
            config = {key: value for key, value in config.items() if key != "effort"}
            if config:
                raw["output_config"] = config
            else:
                raw.pop("output_config", None)
    if (
        model_output
        or temperature is not None
        or evaluation_today is not None
        or model.startswith("deepseek-")
        or model in {LOCAL_MODEL, "claude-haiku-5-5"}
    ):
        body = json.dumps(raw, ensure_ascii=False).encode("utf-8")
        if len(body) > limit:
            raise RequestTooLarge(len(body), limit, "normalized")
    # 不变量：预占=该请求可能的最大费用（输入token<=字节上界，按最高输入价即
    # 未命中价*缓存写倍数；输出<=max_tokens）。无结算的尝试仍按此全额计费。
    # 单价只有一档未命中价（缓存读更便宜），故以其为最高价。
    inputs = min(
        len(body) * INPUT_MARGIN_NUM // INPUT_MARGIN_DEN + INPUT_OVERHEAD_TOKENS,
        price.input_limit,
    )
    charge = price.usage_upper(int(inputs * price.cache_write_multiplier), output)
    return Request(body, charge, output, temperature)


def _normalize_evaluation_date(raw: dict[str, object], today: date) -> None:
    """只校正 CLI 系统消息中的当前日期，保留用户、工具及服务端事件时间。"""
    replacement = f"Today's date is {today.isoformat()}."

    def system_text(content: object) -> object:
        if isinstance(content, str):
            return _CLI_DATE.sub(replacement, content)
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        block["text"] = _CLI_DATE.sub(replacement, text)
        return content

    if "system" in raw:
        raw["system"] = system_text(raw["system"])
    messages = raw.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "system":
                message["content"] = system_text(message.get("content"))


def _normalize_haiku(raw: dict[str, object]) -> None:
    """旧CLI可能省略disabled；新Haiku默认思考，明确落实现有非思考选项。"""
    if "thinking" in raw and raw["thinking"] != {"type": "disabled"}:
        raise ProbeError("blocked", "Haiku接入仅允许已配置的非思考模式")
    raw["thinking"] = {"type": "disabled"}
    config = raw.get("output_config")
    if config is not None:
        if not isinstance(config, dict):
            raise ProbeError("validation", "输出配置必须为对象")
        effort = config.get("effort", "medium")
        if not isinstance(effort, str) or effort not in {"low", "medium", "high"}:
            raise ProbeError("blocked", "Haiku关闭思考时仅支持high或更低effort")
    for key, default in (("temperature", 1), ("top_p", 0.99), ("top_k", None)):
        value = raw.pop(key, None)
        if value is not None and (type(value) not in {int, float} or value != default):
            raise ProbeError("blocked", "Haiku 5.5不接受自定义采样参数")


def _check_blocks(value: object, depth: int = 0) -> None:
    if depth > 30:
        raise ProbeError("validation", "SDK 请求嵌套过深")
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in {"image", "document", "url", "base64", "server_tool_use"}:
            raise ProbeError("blocked", "接入实验不接收多媒体或服务器工具")
        if isinstance(kind, str) and (kind.startswith("web_") or kind.startswith("computer_")):
            raise ProbeError("blocked", "接入实验禁止服务器工具")
        for item in value.values():
            _check_blocks(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_blocks(item, depth + 1)
