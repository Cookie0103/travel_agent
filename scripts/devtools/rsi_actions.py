"""把同版开关的逐次得失与可核实的执行动作配对。共现不能替代单独消融。"""

import json
from pathlib import Path
from typing import Any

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
