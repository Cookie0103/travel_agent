"""把同版开关的逐次得失与可核实的执行动作配对。共现不能替代单独消融。"""

import json
import re
from pathlib import Path
from typing import Any, Literal, NamedTuple

from eval.v3.business_suite import file_hash
from eval.v3.session_acceptance import ACTION_POLICY

type Row = dict[str, Any]


def from_logs(root: Path, number: int, versions: dict[str, str], digest: str) -> Row:
    """只读本机已退役试次。只输出公开题号、序号、动作名和两批缺失的布尔判分。"""
    from scripts.live.session_report import verified_actions

    path = root / f"p{number}-paired/trials.jsonl"
    if file_hash(path) != digest:
        raise ValueError("原始记录摘要不符")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    events = verified_actions(root / f"p{number}-live.log", rows, versions)
    actions = sorted({(e["case_id"], e["repeat"], e["action"]) for e in events if e["executed"]})
    public: Row = dict(source_sha256=digest, executed=[list(a) for a in actions])
    if number in (340, 341):
        public["outcomes"] = [
            {k: r[k] for k in ("arm", "case_id", "repeat", "success", "first_pass")} for r in rows
        ]
    return public


def matched(rows: list[Row], record: Row, report: Row, versions: dict[str, str]) -> Row:
    if record["source_sha256"] != report["source_sha256"]:
        raise ValueError("执行动作与试次不属同一批")
    outcomes = {
        arm: {(r["case_id"], r["repeat"]): r["success"] for r in rows if r["arm"] == arm}
        for arm in ("off", "on")
    }
    off, on = outcomes["off"], outcomes["on"]
    if not on or off.keys() != on.keys():
        raise ValueError("开关试次不匹配")
    by_action: dict[str, set[tuple[str, int]]] = {}
    executed = set()
    for cid, i, action in record["executed"]:
        if (
            type(i) is not int
            or (cid, i) not in on
            or (cid, i) in by_action.get(action, set())
            or ACTION_POLICY.get(action) not in versions
        ):
            raise ValueError("重复、未登记或越界动作")
        by_action.setdefault(action, set()).add((cid, i))
        executed.add((cid, i))
    gained = {k for k in on if on[k] and not off[k]}
    lost = {k for k in on if off[k] and not on[k]}
    covered = gained & executed
    summary = report["intervention"]
    if (len(executed), len(covered), len(lost & executed)) != (
        summary["executed_sessions"],
        summary["gained_vs_off"],
        summary["lost_vs_off"],
    ):
        raise ValueError("动作与原始得失统计不符")
    expected = {k for k, v in summary["action_sessions"].items() if v["executed"] > 0}
    if by_action.keys() != expected:
        raise ValueError("实际动作种类与原始执行记录不符")
    for action, pairs in by_action.items():
        counts = summary["action_sessions"][action]
        if (len(pairs), len(pairs & gained), len(pairs & lost)) != (
            counts["executed"],
            counts["gained"],
            counts["lost"],
        ):
            raise ValueError("单项动作的执行或得失统计不符")
    # 对新稳定的旅程，必须每个由失败转成功的配对都能查到执行动作。
    stable = {c for c, _ in gained if all(on[c, j] for j in (1, 2, 3))}
    return dict(
        gained=len(gained),
        lost=len(lost),
        gained_with_action=len(covered),
        lost_with_action=len(lost & executed),
        newly_stable_with_action=sorted(stable - {c for c, _ in gained - covered}),
        blocks=report["incremental"]["blocks"],
    )


TOOLS = {"update_travel_request": "update", "stage_plan_change": "draft"}
type TrialKey = tuple[str, int]


class ObservedTurn(NamedTuple):
    text: str
    outcomes: tuple[str, ...]

    @property
    def invoked(self) -> bool:
        return any(event.startswith("update_") for event in self.outcomes)


def tool_outcomes(events: list[Row]) -> tuple[str, ...]:
    """同一前台进程按调用序号核对开始与结束。返回正常不能证明实际写入。"""
    started: dict[int, str] = {}
    completed: dict[int, str] = {}
    for e in events:
        i, tool = e.get("call_index"), e["name"]
        if type(i) is not int or i < 1:
            raise ValueError("工具序号无效")
        if e["ev"] == "tool_start" and i not in started:
            if len(started) != len(completed):
                raise ValueError("工具执行重叠，不能确定更新和暂存的先后")
            started[i] = tool
        elif e["ev"] == "tool_end" and started.get(i) == tool and i not in completed:
            if "code" not in e or "timed_out" not in e or "error_class" not in e:
                raise ValueError("工具回执缺少完成状态")
            ok = e["code"] is None and e["timed_out"] is False and e["error_class"] is None
            completed[i] = TOOLS[tool] + ("_ok" if ok else "_rejected")
        else:
            raise ValueError("重复或错配的工具回执")
    if started.keys() != completed.keys():
        raise ValueError("工具调用未完成")
    return tuple(completed[i] for i in started)


def _conversation(directory: Path, row: Row, runs: dict[str, list[Row]]) -> list[ObservedTurn]:
    data = (directory / row["arm"] / row["transcript_path"]).read_text(encoding="utf-8")
    messages = re.findall(r"^用户：(.*?)\n助手：", data, re.M | re.S)
    if len(messages) != len(row["turns"]) or data.count("## 第") != len(messages):
        raise ValueError("对话记录不完整")
    turns = [
        ObservedTurn(text, tool_outcomes(events))
        for text, events in zip(messages, runs.values(), strict=True)
    ]
    for tool, kind in TOOLS.items():
        found = any(e.startswith(kind + "_") for t in turns for e in t.outcomes)
        if found != (tool in row["tools"]["started"]):
            raise ValueError("工具记录不完整")
    return turns


def observed_turns(
    directory: Path, log: Path, rows: list[Row], *, arm: Literal["off", "legacy"] = "off"
) -> dict[TrialKey, list[ObservedTurn]]:
    """只取有模型回执的退役原系统或关组前台话轮，保留没有更新的轮次作为对照。"""
    from scripts.live.session_report import model_receipts

    if arm not in ("off", "legacy"):
        raise ValueError("只允许已退役原系统或关闭组")
    owners = model_receipts(directory, arm)
    pending: dict[str, list[Row]] = {}
    result = {}
    seen: set[str] = set()
    index = 0
    with log.open(encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("TRACE "):
                e = json.loads(line[6:])
                run = e["run"]
                if run not in owners:
                    continue
                if e["ev"] == "worker_start":
                    if run in seen:
                        raise ValueError("重复的对话进程")
                    seen.add(run)
                    pending[run] = []
                if e["ev"] in {"tool_start", "tool_end"} and e["name"] in TOOLS:
                    if run not in pending:
                        raise ValueError("工具没有对应进程")
                    pending[run].append(e)
            if not line.startswith("TRIAL "):
                continue
            if index >= len(rows):
                raise ValueError("未登记的试次")
            r = rows[index]
            index += 1
            if line.split()[1:6] != [
                str(index),
                r["arm"],
                r["case_id"],
                str(r["repeat"]),
                r["status"],
            ] or any(owners[run] != r["trace_id"] for run in pending):
                raise ValueError("试次与模型回执不一致")
            if r["arm"] == arm:
                result[r["case_id"], r["repeat"]] = _conversation(directory, r, pending)
            elif pending:
                raise ValueError("对照组进程串组")
            pending.clear()
    if pending or index != len(rows) or seen != owners.keys():
        raise ValueError("对照组回执不完整")
    return result
