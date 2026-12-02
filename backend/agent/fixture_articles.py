"""有界离线示例。聊天引用与杂志问句均经现有目录工具取证。"""

import re
from urllib.parse import quote, unquote

from backend.agent.runtime import EventSink
from backend.domain.execution import RunContext
from backend.tools.contracts import ToolExecutor
from backend.tools.execution import execute_observed
from backend.tools.travel import DEFINITIONS

_REFERENCE = re.compile(r"请参考攻略\s+([a-zA-Z0-9:_-]{1,100})(?![a-zA-Z0-9:_-])")
_SAMPLE = re.compile(r"向日市|竹の径|竹の広場|古墳垣")
_GUIDE_QUESTION = re.compile(r"哪里|在哪|去哪|有什么|介绍|看点|看什么|竹篱|攻略|开放|营业|几点")
_HOURS = re.compile(r"开放时间|营业时间|几点(?:开放|开门|关门)|现在(?:开放|营业)吗")
_FOLLOWUP = re.compile(
    r"(?:那(?:里)?|它|这里|请问|现在|今天|实时|的|[，, ])*"
    r"(?:开放时间|营业时间|几点(?:开放|开门|关门)|开放吗|营业吗)"
    r"(?:是|多少|呢|吗|[?？。 ])*"
)


async def article_reply(
    executor: ToolExecutor, context: RunContext, prompt: str, history: object, emit: EventSink
) -> str | None:
    reference = _REFERENCE.search(prompt)
    article_id = reference[1] if reference else None
    if not article_id and _FOLLOWUP.fullmatch(prompt) and isinstance(history, list) and history:
        previous = history[-1]
        if isinstance(previous, dict):
            linked = re.search(r"/articles/(rurubu%3A[\w%-]+)#", str(previous.get("assistant", "")))
            article_id = unquote(linked[1]) if linked else None
    if article_id:
        name, arguments = "get_article", {"entity_id": article_id}
    elif len(prompt) <= 100 and _SAMPLE.search(prompt) and _GUIDE_QUESTION.search(prompt):
        name, arguments = "search_content", {"city": "向日市", "query": prompt}
    else:
        return None
    result = await execute_observed(
        executor,
        context,
        name,
        arguments,
        emit,
        definition=next(d for d in DEFINITIONS if d.name == name),
    )
    if result.code:
        return result.suggestion or "暂时无法读取引用的攻略。"
    rows = result.data.get("articles")
    if not isinstance(rows, list) or not rows:
        return "向日市样页没有与这次提问相符的段落，所问内容待查。"
    lines = []
    for row in rows[:1] if article_id else rows:
        if not isinstance(row, dict) or not isinstance(source := row.get("source"), dict):
            continue
        title, body = row["title"], row["text"]
        if _HOURS.search(prompt) or _FOLLOWUP.fullmatch(prompt):
            body = "这篇资料没有记录当前开放时间，待查。"
        passage = row.get("passage_address")
        if isinstance(passage, str):
            href = f"/articles/{quote(str(row['article_id']), safe='')}#{passage.split('#')[1]}"
            title = f"[{title}]({href})"
        label = f"官方样页 · 印刷第 {row['print_page']} 页" if row.get("print_page") else "原始来源"
        lines.append(f"{title}：{body}\n{source['attribution']}。[{label}]({source['source_ref']})")
    return "\n\n".join(lines)
