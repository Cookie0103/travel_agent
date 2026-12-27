"""仅回读指定开发批次。先验证本机整批记录，再拆分模型回答和服务回执。"""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from backend.domain.execution import RunContext, RuntimeEvent
from eval.grading.claims import ClaimFacts, claim_consistency
from eval.v3.cases import ROOT
from eval.v3.phase2_split import Split, frozen_cases
from eval.v3.session_acceptance import _finished

type Events = dict[tuple[str, int], tuple[RuntimeEvent, ...]]


def _turns(
    directory: Path, rows: dict[str, dict[str, Any]], arm: str = "legacy"
) -> dict[str, tuple[str, int]]:
    """按模型成功响应的完整 run_id 绑定试次。一个前台进程可有多个模型请求。"""
    times: dict[str, dict[str, datetime]] = defaultdict(dict)
    for f in (directory / arm / "traces").rglob("*.jsonl"):
        for span in map(json.loads, f.read_bytes().splitlines()):
            a = span["attributes"]
            if (
                span["name"] != "gen_ai.chat"
                or a.get("http.response.status_code") != 200
                or a.get("travel.response_complete") is not True
            ):
                continue
            trace = span["context"]["trace_id"].removeprefix("0x")
            run = a["travel.run_id"]
            start = datetime.fromisoformat(span["start_time"])
            times[trace][run] = min(start, times[trace].get(run, start))
    if times.keys() != rows.keys():
        raise ValueError("模型响应与已登记试次不符")
    owners = {}
    for trace, runs in times.items():
        if len(runs) != len(rows[trace]["turns"]) or len(set(runs.values())) != len(runs):
            raise ValueError("无法确定用户话轮次序")
        for i, run in enumerate(sorted(runs, key=runs.__getitem__), 1):
            if run in owners:
                raise ValueError("模型进程重复")
            owners[run] = (trace, i)
    return owners


def event_index(root: Path, owners: dict[str, tuple[str, int]]) -> Events:
    """按完整 run 和目录中的用户、会话绑定。只读属于已登记批次的话轮。"""
    from backend.providers.claude_agent.events import EVENT

    result: Events = {}
    for path in root.glob("*/*/events-*.jsonl"):
        run = path.stem.removeprefix("events-")
        if run not in owners:
            continue
        key = owners[run]
        events = tuple(EVENT.validate_json(line) for line in path.read_bytes().splitlines())
        started = {}
        finished = set()
        for e in events:
            if (
                str(e.context.run_id) != run
                or str(e.context.session_id) != path.parent.name
                or str(e.context.user_id) != path.parent.parent.name
            ):
                raise ValueError("服务回执和用户话轮不符")
            call = e.tool_call_id
            if e.kind == "tool_started":
                if not call or call in started or not e.tool_name:
                    raise ValueError("工具回执缺标识或重复")
                started[call] = e.tool_name
            if e.kind == "tool_finished":
                if (
                    not call
                    or call in finished
                    or not e.tool_name
                    or started.get(call) != e.tool_name
                ):
                    raise ValueError("完成回执与调用不匹配")
                finished.add(call)
        terminals = {"completed", "failed", "cancelled"}
        if (
            not events
            or events[0].kind != "started"
            or events[-1].kind not in terminals
            or any(e.kind == "started" or e.kind in terminals for e in events[1:-1])
            or key in result
            or started.keys() != finished
        ):
            raise ValueError("服务回执重复或不完整")
        result[key] = events
    if len(result) != len(owners):
        raise ValueError("服务回执缺失")
    return result


# 两个摘要依次绑定 trials.jsonl 原字节、按试次顺序拼接的 UTF-8 对话文件摘要。
_BATCHES = {
    340: (
        "21595cbc7e5fc8f10519f510a250869d015f204dd091de2e7b0e24fb78d6766d",
        "100e5b1a6326038f53741e4f9c94f15e4a6e4153e00629ff5ba344e1fd1b9abf",
    ),
    341: (
        "7b70af579ca729924b653381054bc5465c77f4e5a7b54fcd8c1fbe74679cc43e",
        "41a7dbb3df9891588192e4324b11e98796afbefa0d483e52d5a6cd2dcfaeea6b",
    ),
    343: (
        "6c1a0b554fd7c2ba2b885d6bd57443d1d4b5e68b6bd6d69d7d5050aaf846a5a8",
        "0cd4fe0fb463e89ee764a5fc9f2475f3f2f94d0cb1358e3ff6d52da218e8d308",
    ),
    344: (
        "0ff1f2062637fb9d30874702bec946f1ea8cfb3ed3d1f842880e38a3336cabee",
        "c1bd7566276f0664a73b932ff644a04d06222c8b400744833d771933aa017f5c",
    ),
}


@dataclass(frozen=True)
class Receipt:
    answer: str
    issued: frozenset[str] = frozenset()
    previous: frozenset[str] = frozenset()
    clicked: str | None = None
    text: str = ""
    tools: tuple[str, ...] = ()
    events: tuple[RuntimeEvent, ...] = ()

    @property
    def front_cards(self) -> frozenset[str]:
        """当前轮发送前的前台展示。只有附录时无法确认异步卡片已出现。"""
        if not self.events:
            return (
                self.issued - {"memory_confirm"}
                if "memory_extractor" in self.tools
                else self.issued
            )
        result: set[str] = set()
        for e in self.events:
            if e.kind != "presentation" or e.code or not e.presentation:
                continue
            data = e.presentation.get("data")
            if not isinstance(data, dict) or any(
                x.get("status") in ("empty", "error", "failed") for x in (e.presentation, data)
            ):
                continue
            if data.get("component") == "choice":
                kind = data.get("kind")
                if isinstance(kind, str) and kind:
                    result.add(kind)
            elif data.get("component") == "hotel_comparison" and any(
                isinstance(items, list) and items
                for items in (data.get("cards"), data.get("segments"))
            ):
                result.add("hotel_comparison")
        return frozenset(result)

    @property
    def cards(self) -> frozenset[str]:
        """后台抽取发生在回复完成后，仅用于复算原判及下一轮上下文。"""
        if not self.events:
            return self.issued
        if "memory_confirm" in self.issued and "memory_extractor" in self.tools:
            return self.front_cards | {"memory_confirm"}
        return self.front_cards


@dataclass(frozen=True)
class Session:
    source: str
    turns: tuple[Receipt, ...]
    success: bool
    other_pass: bool
    reproducible: bool = True


def verdict(turn: Receipt, answer: str) -> dict[str, bool | None]:
    """只复原发卡事件。其余事实用来检查文字侧差异，不推断订单或保存状态。"""
    context = turn.events[0].context if turn.events else RunContext(UUID(int=0))
    events = tuple(e for e in turn.events if not e.presentation) + tuple(
        RuntimeEvent(
            context,
            "presentation",
            presentation={
                "data": (
                    {"component": "hotel_comparison", "cards": True}
                    if kind == "hotel_comparison"
                    else {"component": "choice", "kind": kind}
                )
            },
        )
        for kind in sorted(turn.cards)
    )
    return claim_consistency(answer, events, facts=ClaimFacts())


def _restore(row: dict[str, Any], transcript: str, index: Events | None = None) -> Session:
    sections = re.split(r"\n## 第\d+轮（[^\n]+）\n", transcript.split("## 服务器状态")[0])[1:]
    previous: frozenset[str] = frozenset()
    owner = None
    turns: list[Receipt] = []
    for i, (t, body) in enumerate(zip(row["turns"], sections, strict=True), 1):
        events = index[row["trace_id"], i] if index is not None else ()
        user, sep, response = body.partition("\n助手：")
        answer = t["answer"]
        if t["index"] != i or not sep or not response.startswith(answer + "\n"):
            raise ValueError("前台回答和试次不符")
        identity = (
            t["user"],
            events[0].context.user_id if events else None,
            events[0].context.session_id if events else None,
        )
        if identity != owner:
            owner, previous = identity, frozenset()
        # 回答正文即使包含表面相同的“发出卡片”字样，也不能充当回执。
        footer = response[len(answer) + 1 :]
        issued = {
            kind
            for line in re.findall(r"^发出卡片：([a-z_、]+)$", footer, re.M)
            for kind in line.split("、")
        }
        if any(x["turn"] == i and x["cards"] for x in row["hotel_presentations"]):
            issued.add("hotel_comparison")
        tools = tuple(
            entry.partition("=")[0]
            for line in re.findall(r"^工具：(.+)$", footer, re.M)
            for entry in line.split("；")
            if not entry.startswith("memory_extractor=") or entry == "memory_extractor=ok"
        )
        click = re.search(r"（点击([a-z_]+)卡：[^）]+）$", user)
        turn = Receipt(
            answer,
            frozenset(issued),
            previous,
            click[1] if click else None,
            user.removeprefix("用户："),
            tools,
            events,
        )
        turns.append(turn)
        previous = turn.cards
    mismatch = any(verdict(t, t.answer)["card"] is False for t in turns)
    # 对话附录只有选择卡摘要，未必等于全量 presentation 事件。差异留在分母中，
    # 不拿原判标签驱动改写。任何触及该行的改动都不能入选。
    reproduced = mismatch == ("card" in row["claim_violations"])
    other = (
        all(row["flags"][k] is True for k in ("hard_pass", "memory_ok", "tool_ok"))
        and _finished(row)
        and row["infra_error"] is None
        and not set(row["claim_violations"]) - {"card"}
    )
    return Session(row["seed_id"], tuple(turns), row["success"], other, reproduced)


def _events(base: Path, rows: list[dict[str, Any]]) -> Events:
    result: Events = {}
    seen: set[str] = set()
    for arm in sorted({row["arm"] for row in rows}):
        group = {r["trace_id"]: r for r in rows if r["arm"] == arm}
        owners = _turns(base, group, arm)
        if seen.intersection(owners) or result.keys() & set(owners.values()):
            raise ValueError("不同组的前台回执重叠")
        seen.update(owners)
        # 旧版 A/B 运行在对应的只读快照内。其他组运行在当前开发树。
        cache = base.parent / f"p343-{arm}/.cache" if arm in ("a", "b") else base.parent
        result.update(event_index(cache / "sessions", owners))
    if len(result) != sum(len(r["turns"]) for r in rows):
        raise ValueError("前台话轮未逐一对应")
    return result


def sessions(split: Split, *, with_events: bool = False) -> tuple[Session, ...]:
    allowed = {c.case_id: c.seed_id for c in frozen_cases(split)}
    result = []
    for n in (340, 341) if split == "reflection" else (343, 344):
        base = ROOT / f".cache/p{n}-paired"
        raw = (base / "trials.jsonl").read_bytes()
        if hashlib.sha256(raw).hexdigest() != _BATCHES[n][0]:
            raise ValueError("试次摘要不符")
        digest = hashlib.sha256()
        rows = [json.loads(line) for line in raw.splitlines()]
        if any(not r["seed_id"] or r["seed_id"] != allowed.get(r["case_id"]) for r in rows):
            raise ValueError("来源不属于指定开发分区")
        index = _events(base, rows) if with_events else None
        for row in rows:
            transcript = (base / row["arm"] / row["transcript_path"]).read_text(encoding="utf-8")
            digest.update(hashlib.sha256(transcript.encode()).digest())
            result.append(_restore(row, transcript, index))
        if digest.hexdigest() != _BATCHES[n][1]:
            raise ValueError("回执摘要不符")
    return tuple(result)
