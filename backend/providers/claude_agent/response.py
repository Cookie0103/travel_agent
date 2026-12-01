"""解析完整 SSE 的费用摘要，缺最终 usage 或重复终止时拒绝退款。"""

import json
from collections.abc import Iterable, Mapping
from datetime import datetime

from backend.limits import LOCAL_MODEL, Currency, ProbeError, price_for, settlement_price
from backend.providers.claude_agent.request import Request


def message_stopped(frame: bytes) -> bool:
    """完整SSE帧标记协议结束；费用和内容仍由summarize统一校验。"""
    try:
        return any(event.get("type") == "message_stop" for event in _events(frame))
    except (ValueError, UnicodeError):
        raise ProbeError("provider_error", "上游SSE帧格式无效，保留预占") from None


def summarize(
    content: bytes,
    request: Request,
    model: str,
    currency: Currency = "CNY",
    *,
    requested_at: datetime | None = None,
) -> dict[str, object]:
    try:
        events = _events(content)
        kinds = [e.get("type") for e in events]
        if (
            kinds.count("message_start") != 1
            or kinds.count("message_stop") != 1
            or kinds.count("message_delta") != 1
            or kinds[0] != "message_start"
            or kinds[-1] != "message_stop"
            or kinds[-2] != "message_delta"
            or "error" in kinds
        ):
            raise ValueError
        tools = _check_blocks(events[1:-2])
        start = events[0]["message"]
        end = next(e for e in events if e.get("type") == "message_delta")
        if not isinstance(start, dict) or start.get("model") != model:
            raise ValueError
        delta = end.get("delta")
        if not isinstance(delta, dict) or delta.get("stop_reason") not in {
            "end_turn",
            "tool_use",
            "max_tokens",
            "stop_sequence",
        }:
            raise ValueError
        initial, final = start.get("usage"), end.get("usage")
        if not isinstance(initial, dict) or not isinstance(final, dict):
            raise ValueError
        tokens = _tokens(initial, final, local_estimate=model == LOCAL_MODEL)
    except (ValueError, TypeError, KeyError, StopIteration, UnicodeError, IndexError):
        raise ProbeError("provider_error", "上游 SSE 或最终 usage 不完整，保留全部预占") from None
    inputs = sum(v for k, v in tokens.items() if k != "output_tokens")
    price = price_for(model)
    if currency != price.currency:
        raise ProbeError("blocked", "响应费用币种与模型不一致")
    if inputs > price.input_limit:
        raise ProbeError("blocked", "上游输入超出模型上下文上界")
    # 无缓存TTL明细时，Claude写缓存统一按更高的1小时价格保守结算。
    weighted_inputs = inputs + int(
        tokens["cache_creation_input_tokens"] * (price.cache_write_multiplier - 1)
    )
    peak_estimate = price.usage_upper(
        weighted_inputs, tokens["output_tokens"], cached_inputs=tokens["cache_read_input_tokens"]
    )
    if peak_estimate > request.charge or tokens["output_tokens"] > request.max_output:
        raise ProbeError("blocked", "上游 usage 超出预占上界，停止后续请求")
    estimate = settlement_price(model, requested_at).usage_upper(
        weighted_inputs, tokens["output_tokens"], cached_inputs=tokens["cache_read_input_tokens"]
    )
    result: dict[str, object] = {
        "model": model,
        "stop_reason": delta["stop_reason"],
        "tool_names": sorted(tools),
        "events": sorted({str(k) for k in kinds}),
        **tokens,
        "currency": currency,
        "usage_cost_upper": str(estimate),
        "reserved": str(request.charge),
    }
    if model == LOCAL_MODEL and type(opening := initial.get("input_tokens")) is int:
        result["opening_input_tokens"] = opening
    if currency == "CNY":
        result.update(usage_cost_upper_cny=str(estimate), reserved_cny=str(request.charge))
    if request.temperature is not None:
        result["temperature"] = request.temperature
    return result


def cache_hit_rate(tokens: Mapping[str, object]) -> float | None:
    """缓存读/全部输入；input_tokens只含未命中部分。缺字段或无输入时为None，不按0计。"""
    counts = [
        value
        for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        if type(value := tokens.get(key)) is int and value >= 0
    ]
    if len(counts) != 3 or not sum(counts):
        return None
    return counts[1] / sum(counts)


def cache_totals(rows: Iterable[object]) -> dict[str, object] | None:
    """多次请求的输入token合计与命中率；任一行缺字段则整体未知，不用部分样本冒充。"""
    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    measured = [row for row in rows if isinstance(row, Mapping)]
    if not measured or not all(
        all(type(row.get(key)) is int and row[key] >= 0 for key in keys) for row in measured
    ):
        return None
    totals: dict[str, object] = {key: sum(int(row[key]) for row in measured) for key in keys}
    totals["cache_hit_rate"] = cache_hit_rate(totals)
    return totals


def _events(content: bytes) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in content.decode("utf-8").splitlines():
        if not line.startswith("data:"):
            continue
        event: object = json.loads(line[5:])
        if not isinstance(event, dict):
            raise ValueError
        if event.get("type") != "ping":
            events.append({str(k): v for k, v in event.items()})
    return events


def travel_call_ids(content: bytes) -> set[str]:
    """仅从已校验的响应中提取旅行工具调用编号，用于同轮出站回执。"""
    return {
        block["id"]
        for event in _events(content)
        if event.get("type") == "content_block_start"
        and isinstance(block := event.get("content_block"), dict)
        and block.get("type") == "tool_use"
        and isinstance(name := block.get("name"), str)
        and name.startswith("mcp__travel__")
        and isinstance(block.get("id"), str)
    }


def _tokens(
    initial: dict[str, object], final: dict[str, object], *, local_estimate: bool
) -> dict[str, int]:
    # Ollama 在起始帧可能给出估算，终止帧才有实测未缓存与缓存输入数。
    input_usage = final if local_estimate else initial
    result: dict[str, int] = {}
    for key in (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
    ):
        value = (
            final.get(key)
            if key == "output_tokens"
            else input_usage.get(key, 0 if "cache" in key else None)
        )
        if type(value) is not int or value < 0:
            raise ValueError
        result[key] = value
    initial_output = initial.get("output_tokens")
    if type(initial_output) is not int or not 0 <= initial_output <= result["output_tokens"]:
        raise ValueError
    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        if key in final and not local_estimate:
            value = final[key]
            if type(value) is not int or value < result[key]:
                raise ValueError
            result[key] = value
    return result


def _check_blocks(events: list[dict[str, object]]) -> set[str]:
    opened: set[int] = set()
    seen: set[int] = set()
    tools: set[str] = set()
    for event in events:
        kind, index = event.get("type"), event.get("index")
        if type(index) is not int or index < 0:
            raise ValueError
        if kind == "content_block_start" and index not in seen:
            block = event.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name")
                if not isinstance(name, str) or not name:
                    raise ValueError
                tools.add(name)
            opened.add(index)
            seen.add(index)
        elif kind == "content_block_delta" and index in opened:
            continue
        elif kind == "content_block_stop" and index in opened:
            opened.remove(index)
        else:
            raise ValueError
    if opened:
        raise ValueError
    return tools
