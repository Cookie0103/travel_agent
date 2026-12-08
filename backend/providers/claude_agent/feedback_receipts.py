"""核对真正送到供应商的工具结果，不保存消息正文或工具参数。"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import get_args

from backend.domain.draft_feedback import FeedbackSignal


@dataclass
class FeedbackReceipts:
    hints: dict[str, str]
    calls: set[str] = field(default_factory=set)
    seen: set[str] = field(default_factory=set)

    def accepted(self, request: bytes, at: datetime) -> dict[str, str]:
        delivered: dict[str, str] = {}
        messages = json.loads(request).get("messages")
        if not isinstance(messages, list):
            return delivered
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            blocks = message.get("content")
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                identifier = block.get("tool_use_id")
                if not isinstance(identifier, str) or identifier not in self.calls:
                    continue
                for signal in self.match(block.get("content")):
                    if signal not in self.seen:
                        delivered[signal] = at.isoformat()
                        self.seen.add(signal)
        return delivered

    def match(self, content: object) -> set[str]:
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else content
        found: set[str] = set()
        if not isinstance(parts, list):
            return found
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "text":
                continue
            text = part.get("text")
            if not isinstance(text, str):
                continue
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            feedback = payload.get("draft_feedback") if isinstance(payload, dict) else None
            if not isinstance(feedback, dict):
                continue
            hints, todos = feedback.get("hints"), feedback.get("todos")
            # 空指令包是仅事实消融组。回执仅含登记信号名，与历史指令回执区分。
            if not self.hints and isinstance(todos, dict):
                found.update(
                    "fact:" + signal
                    for signal in (*get_args(FeedbackSignal.__value__), "day_too_sparse")
                    if isinstance(todos.get(signal), list) and todos[signal]
                )
            if isinstance(hints, dict) and isinstance(todos, dict):
                found.update(
                    key
                    for key, expected in self.hints.items()
                    if hints.get(key) == expected and todos.get(key)
                )
        return found
