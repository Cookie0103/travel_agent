"""受控SDK进程的私有事件日志；父进程逐行读取以持久化UI进度，不重跑工具。"""

from dataclasses import replace
from pathlib import Path

from pydantic import TypeAdapter

from backend.agent.runtime import EventSink
from backend.domain.execution import RunContext, RuntimeEvent

EVENT = TypeAdapter(RuntimeEvent)
EVENT_LIMIT = 65_536
# 一次酒店展示可含六段的全卡和仅服务端可读的回放记录；仍限制单行，避免无界读取。
HOTEL_EVENT_LIMIT = 1_048_576


class EventReader:
    def __init__(self, path: Path, context: RunContext, emit: EventSink | None) -> None:
        self.path, self.context, self.emit = path, context, emit
        self.offset = 0

    def drain(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as stream:
            stream.seek(self.offset)
            while line := stream.readline(HOTEL_EVENT_LIMIT + 1):
                if len(line) > HOTEL_EVENT_LIMIT:
                    raise ValueError("SDK事件超过长度上限")
                if not line.endswith("\n"):
                    break
                event = EVENT.validate_json(line)
                if len(line) > EVENT_LIMIT:
                    panel = (event.presentation or {}).get("data")
                    if not (
                        event.kind == "presentation"
                        and isinstance(panel, dict)
                        and panel.get("component") == "hotel_comparison"
                    ):
                        raise ValueError("SDK事件超过长度上限")
                if event.context != self.context:
                    raise ValueError("SDK事件身份不匹配")
                if self.emit is not None and event.kind not in {"completed", "failed", "cancelled"}:
                    self.emit(event)
                self.offset = stream.tell()


def save_event(path: Path, event: RuntimeEvent) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        # JSON 转义一个字符最多六字节。长文本分行传递，事件读取仍可有界。
        if event.kind == "text" and len(event.text) > EVENT_LIMIT // 8:
            step = EVENT_LIMIT // 8
            for start in range(0, len(event.text), step):
                part = replace(event, text=event.text[start : start + step])
                stream.write(EVENT.dump_json(part).decode("utf-8") + "\n")
        else:
            stream.write(EVENT.dump_json(event).decode("utf-8") + "\n")
        stream.flush()
