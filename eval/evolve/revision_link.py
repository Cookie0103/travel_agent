"""只能在反思区学习写后失败→同工具修正的序列，完全不读取参数或回复内容。"""

import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.tools.party_recovery import Action
from eval.v3.phase2_split import frozen_cases

type Row = dict[str, Any]


def discover(log: Path) -> list[Row]:
    cases = {c.case_id: c.seed_id for c in frozen_cases("reflection")}
    last: dict[str, list[Row]] = defaultdict(list)
    sequences: dict[
        tuple[str, str, str, tuple[str, ...]], list[tuple[str, str, str, bool, float | None, bool]]
    ] = defaultdict(list)
    completed: set[tuple[str, str, str]] = set()
    workers: set[str] = set()
    live: set[str] = set()
    started: dict[tuple[str, int], str] = {}
    ended: set[tuple[str, int]] = set()
    for line in log.read_text(encoding="utf-8").splitlines():
        if line.startswith("TRACE "):
            e = json.loads(line[6:])
            run = e["run"]
            if e["ev"] == "worker_start":
                if not run or run in workers:
                    raise ValueError("工作进程重复")
                workers.add(run)
                live.add(run)
            if e["ev"] == "worker_end":
                live.remove(run)
            if e["ev"] in ("tool_start", "tool_end"):
                token = run, e["call_index"]
                if run not in live or token in ended:
                    raise ValueError("重复或越界回执")
                if e["ev"] == "tool_start":
                    if token in started:
                        raise ValueError("重复开始")
                    started[token] = e["name"]
                else:
                    if started.pop(token, None) != e["name"]:
                        raise ValueError("工具回执不匹配")
                    ended.add(token)
                    last[run].append(e)
        if line.startswith("TRIAL "):
            _, index, arm, cid, n, status, *_ = line.split()
            if live or started:
                raise ValueError("试次仍有未完成的工具或进程")
            if cid not in cases or not cases[cid]:
                raise ValueError("仅接受反思区")
            if int(index) != len(completed) + 1 or (arm, cid, n) in completed:
                raise ValueError("重复或缺失试次")
            completed.add((arm, cid, n))
            for tools in last.values():
                for i in range(1, len(tools)):
                    prior, failed = tools[i - 1 : i + 1]
                    if (
                        prior["code"] is not None
                        or failed["code"] is None
                        or failed["call_index"] != prior["call_index"] + 1
                    ):
                        continue
                    key = (
                        prior["name"],
                        failed["name"],
                        failed["code"],
                        tuple((failed.get("detail") or [])[:2]),
                    )
                    ok = False
                    gap = None
                    if i + 1 < len(tools):
                        nxt = tools[i + 1]
                        ok = (
                            nxt["name"] == failed["name"]
                            and nxt["code"] is None
                            and nxt["call_index"] == failed["call_index"] + 1
                        )
                        if ok:
                            gap = (
                                datetime.fromisoformat(nxt["ts"])
                                - datetime.fromisoformat(failed["ts"])
                            ).total_seconds()
                    sequences[key].append(
                        (str(cases[cid]), index, arm, ok, gap, status == "passed")
                    )
            last.clear()
    if last or live or started or not completed:
        raise ValueError("试次不完整")
    results: list[Row] = []
    for (source, action, code, detail), r in sequences.items():
        repairs = sum(item[3] for item in r)
        journeys = len({item[0] for item in r if item[3]})
        results.append(
            dict(
                previous=source,
                failed=action,
                code=code,
                reason=detail,
                seen=len(r),
                sessions=len({item[1] for item in r}),
                journeys=journeys,
                recovered=repairs,
                passed=sum(item[5] for item in r),
                arms=dict(Counter(item[2] for item in r)),
                recover_gap_s=sorted(item[4] for item in r if item[3]),
                supported=journeys >= 2 and repairs >= 3 and repairs == len(r),
            )
        )
    return sorted(
        results, key=lambda x: (x["supported"], x["recovered"], x["sessions"]), reverse=True
    )


def select_link(rows: list[Row]) -> bool:
    # 仅允许把已审核的执行器能力用于命中的依赖边。
    return any(
        r["supported"]
        and r["sessions"] >= 3
        and r["journeys"] >= 2
        and r["recovered"] == r["seen"]
        and r["previous"] == "update_travel_request"
        and r["failed"] == "update_conversation_state"
        and r["code"] == "conflict"
        and tuple(r["reason"]) == ("service:409", "revision_stale")
        for r in rows
    )


def learned_pair() -> tuple[bool, tuple[Action, ...]]:
    from eval.evolve.party import examples, search, select

    data = json.loads((Path(__file__).with_name("p341-actions.json")).read_bytes())
    best = select(search(examples()))
    if best.stage != "on_update" or not best.actions:
        raise ValueError("同行恢复策略发生变化")
    return select_link(data["sequences"]), best.actions


if __name__ == "__main__":
    from eval.v3.business_suite import file_hash

    log = Path(".cache/p341-live.log")
    frozen = json.loads(Path("docs/phase2/evidence/monthly/party-recheck.json").read_bytes())
    if file_hash(Path(".cache/p341-paired/trials.jsonl")) != frozen["assessment"]["source_sha256"]:
        raise ValueError("反思区试次与核账不一致")
    trial_order = [
        [c[2], c[3], int(c[4])]
        for text in log.read_text(encoding="utf-8").splitlines()
        if text.startswith("TRIAL ")
        for c in [text.split()]
    ]
    if trial_order != frozen["registration"]["schedule"]:
        raise ValueError("反思区顺序与登记不一致")
    print(
        json.dumps(
            dict(source_sha256=file_hash(log), sequences=discover(log)),
            ensure_ascii=False,
            indent=2,
        )
    )
