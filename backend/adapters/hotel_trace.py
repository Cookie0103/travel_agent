"""将数据库中的酒店选择记录投影成 Langfuse 可筛选的事件，仅导出约定的统计字段。"""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from opentelemetry.trace import Span, Tracer, set_span_in_context


@dataclass(frozen=True)
class HotelObservation:
    sequence: int
    occurred_at: datetime
    summary: Mapping[str, object]


def export_hotel_observation(
    tracer: Tracer,
    parent: Span,
    record: HotelObservation,
    context: Mapping[str, str | bool | int | float | tuple[str, ...]],
) -> None:
    """每个住宿段单列一次决策。空列表或评分失败也保留展示时刻和原因。"""
    summary = record.summary
    raw = summary.get("selection")
    selection = raw if isinstance(raw, dict) else {}
    groups = selection.get("groups")
    when = int(record.occurred_at.timestamp() * 1_000_000_000)
    prefix = "langfuse.observation.metadata."
    for group in groups if isinstance(groups, list) and groups else [{}]:
        if not isinstance(group, dict):
            continue
        attrs: dict[str, str | bool | int | float | tuple[int, ...] | tuple[str, ...]] = {
            **context,
            "langfuse.observation.type": "event",
            prefix + "sequence": record.sequence,
            prefix + "simulated": True,
        }
        for field in ("status", "source", "parameter_version", "policy_version", "terms_version"):
            code = summary.get(field, selection.get(field))
            if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", code):
                attrs[prefix + field] = code
        reason = group.get("reason", selection.get("reason"))
        if isinstance(reason, str) and re.fullmatch("[a-z_]{1,64}", reason):
            attrs[prefix + "reason"] = reason
        reasons = summary.get("reasons")
        if isinstance(reasons, list) and reasons:
            attrs[prefix + "reasons"] = tuple(
                r for r in reasons if isinstance(r, str) and re.fullmatch("[a-z_]{1,64}", r)
            )
        numbers = {key: summary.get(key) for key in ("request_revision", "total_jpy")}
        for field in (
            "segment",
            "candidate_count",
            "eligible_count",
            "shown_count",
            "candidate_cards",
            "shown_cards",
            "baseline_jpy",
            "selected_jpy",
            "baseline_booking_probability",
            "selected_booking_probability",
            "baseline_trust_discount",
            "selected_trust_discount",
        ):
            numbers[field] = group.get(field)
        for field, value in numbers.items():
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            ):
                attrs[prefix + field] = value
        for field in ("membership_changed", "order_changed"):
            if isinstance(value := group.get(field), bool):
                attrs[prefix + field] = value
        for field in ("baseline_order", "selected_order"):
            order = group.get(field)
            if isinstance(order, (list, tuple)) and all(type(i) is int for i in order):
                attrs[prefix + field] = tuple(order)
        span = tracer.start_span(
            "hotel.recommendation",
            context=set_span_in_context(parent),
            attributes=attrs,
            start_time=when,
        )
        span.end(end_time=when)
