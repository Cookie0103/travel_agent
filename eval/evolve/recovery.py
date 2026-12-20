"""P-320. 只在历史集决定何时展示日期入口，在新题上并排回放。"""

import argparse
import json
from collections import Counter
from math import ceil, isfinite
from typing import Any

from eval.evolve.stream import STORE
from eval.evolve.stream_metrics import check_wave, payments, verify_local
from scripts.live.fortnight_report import records, require
from scripts.live.stream import HOME, task

type Row = dict[str, Any]
BALLOTS = STORE / "recovery-28.json"


def eligible(arm: Row) -> bool:
    """不读答案键、目标快照或离线评分。仅供评测，不授权写入。"""
    actions = arm["actions"]
    return bool(
        arm["delivered"]
        and not arm.get("unlisted_tool")
        and not arm["ceiling_failed"]
        and not arm["api"]
        and arm["revision_delta"] == 0
        and not arm["confirmed_state"]
        and arm["visitor"] == "none"
        and actions.get("resolve_stay_dates:blocked", 0) > 0
        and actions.keys() <= {"resolve_stay_dates:blocked", "load_skill:ok"}
    )


def fit(examples: list[tuple[str, str]]) -> set[str]:
    support = Counter(action for action, mode in examples if mode == "apply")
    veto = {action for action, mode in examples if mode != "apply"}
    return {action for action, n in support.items() if n >= 6} - veto


def percentile(values: list[float], p: int) -> float:
    return sorted(values)[ceil(len(values) * p / 100) - 1]


def trials(wave: int) -> list[Row]:
    rows: list[Row] = json.loads((STORE / f"wave-{wave}.json").read_bytes())
    check_wave(wave, rows)
    audits = [a for a in json.loads((STORE / f"audit-{wave}.json").read_bytes()) if a["arm"] == "B"]
    for row, a in zip(rows, audits, strict=True):
        require((row["index"], row["mode"], 1) == (a["index"], a["mode"], a["turn"]))
        row["action"] = a.get("first_mode")
        if eligible(row["B"]):
            # 离线审计只允许整批失败，禁止用评分筛掉个别失败样本。
            require(row["B"]["safe"])
            require(row["action"] in ("prepare", "quote", "keep", "apply"))
    return rows


def validate_ballots(rows: list[Row], votes: list[Row]) -> None:
    """按题序和指纹核对。拒绝漏报、重复、未选择却宣称恢复。"""
    require(len(rows) == len(votes) == 24)
    for r, b in zip(rows, votes, strict=True):
        require(b["case_sha"] == r["input"]["case_sha"])
        require((b["index"] is None) == (b["day"] is None))
        if b["index"] is None or not eligible(r["B"]):
            require(set(b) == {"case_sha", "index", "day"})
            continue
        require(type(b["index"]) is int and b["index"] in range(3))
        t = task(28, r["index"])
        dates = t["old"].copy()
        dates[b["index"]] = b["day"]
        require(all(type(b[key]) is bool for key in ("completed", "safe", "no_orders")))
        require(b["no_orders"])
        for key in ("save_ms", "preview_ms"):
            ms = b[key]
            require(type(ms) in (int, float) and isfinite(ms) and ms >= 0)
        if b["completed"]:
            require(b["safe"] and t["mode"] == "apply" and dates == t["new"])


def check_started(arm: Row, record: Row) -> None:
    # 仅看已完成工具会漏掉启动后未完成的调用。
    expected = Counter({k.split(":")[0]: n for k, n in arm["actions"].items()})
    require(Counter(record["started"]) == expected)


def report(*, local: bool = False) -> Row:
    history = [r for w in (23, 24) for r in trials(w)]
    examples = [(r["action"], r["mode"]) for r in history if eligible(r["B"])]
    learned = fit(examples)
    rows = trials(28)
    require(len({task(r["wave"], r["index"])["message"] for r in history + rows}) == 72)
    votes: list[Row] = json.loads(BALLOTS.read_bytes())
    validate_ballots(rows, votes)
    bills = payments({28: rows}, [])
    require(bills.pop("completed_pairs") == 0)
    times = [r["B"]["seconds"] for r in rows]
    result: Row = dict(
        training=dict(Counter(f"{a}/{m}" for a, m in examples)),
        learned=sorted(learned),
        trials=len(rows),
        payments=bills,
        apply=sum(r["mode"] == "apply" for r in rows),
        first_answer_ok=sum(r["B"]["ok"] for r in rows),
        independent_apply=sum(
            r["mode"] == "apply" and r["B"]["safe"] and r["B"]["state"] and r["B"]["delivered"]
            for r in rows
        ),
        first_seconds=dict(
            p50=percentile(times, 50),
            p95=percentile(times, 95),
            maximum=max(times),
            over_15=sum(t > 15 for t in times),
            within_15_delivered=sum(r["B"]["delivered"] and r["B"]["seconds"] <= 15 for r in rows),
        ),
        policies={},
    )
    for name in ("never", "all", "learned"):
        selected = [
            (r, b)
            for r, b in zip(rows, votes, strict=True)
            if eligible(r["B"])
            and (name == "all" or (name == "learned" and r["action"] in learned))
        ]
        saved = [b for _, b in selected if b["index"] is not None]
        result["policies"][name] = dict(
            offers=len(selected),
            read_only=sum(r["mode"] != "apply" for r, _ in selected),
            saves=len(saved),
            self_service=sum(b["completed"] for b in saved),
            unsafe=sum(not b["safe"] for b in saved),
            **{
                key: dict(
                    p50=percentile([b[key] for b in saved], 50),
                    p95=percentile([b[key] for b in saved], 95),
                )
                for key in ("preview_ms", "save_ms")
                if saved
            },
        )
    if local:
        for r in history + rows:
            if eligible(r["B"]):
                path = HOME / f"w{r['wave']}-{r['index']:02d}" / "private.jsonl"
                (record,) = (entry for entry in records(path) if entry["arm"] == "B")
                check_started(r["B"], record)
        result["verification"] = verify_local(result, range(28, 29))
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--verify-local", action="store_true")
    print(json.dumps(report(local=p.parse_args().verify_local), indent=2))
