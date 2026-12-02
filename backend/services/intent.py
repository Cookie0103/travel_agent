"""每轮可选的本地题外判断。主任务及结构化操作依旧由原服务完成。"""

import asyncio
from collections.abc import Mapping

from pydantic import JsonValue

from backend.adapters.decision_model import DecisionClient, Signal

SCOPE_REPLY = "我可以帮你查酒店、景点和交通，或安排和修改旅行行程。你想先了解哪一项？"
OFF_TOPIC = Signal(
    "off_topic",
    "这条消息是什么类型的任务？",
    "编程、数学、文案等其他领域的独立任务",
    "旅行咨询、行程调整或简短的跟进",
)


def local_intent_client(port: int) -> DecisionClient:
    return DecisionClient(f"http://127.0.0.1:{port}", "Qwen2.5-1.5B-Instruct", "989aa79", None)


async def off_topic(client: DecisionClient, text: str, snapshot: Mapping[str, object]) -> bool:
    history = snapshot.get("recent_dialogue")
    previous = history[-1] if isinstance(history, list) and history else {}
    conversation = snapshot.get("conversation")
    tasks = conversation.get("pending_tasks") if isinstance(conversation, dict) else None
    state: dict[str, JsonValue] = {"用户原话": text[:900]}
    if isinstance(previous, dict) and previous.get("assistant"):
        state["上一问"] = str(previous["assistant"])[-200:]
    if isinstance(tasks, list) and tasks:
        state["当前待办"] = [str(t) for t in tasks[:2]]
    if snapshot.get("awaiting_hotel_selection"):
        state["等待用户选房"] = True
    try:
        async with asyncio.timeout(3):
            verdict = await client.score(state, (OFF_TOPIC,))
    except TimeoutError:
        return False
    return (
        len(text) <= 900
        and verdict is not None
        and min(verdict.forward["off_topic"], verdict.reversed["off_topic"]) >= 0.85
    )
