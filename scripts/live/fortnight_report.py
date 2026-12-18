"""本机只读核账。只输出按实验汇总的数字、散列及封闭码，不输出会话、回答或供应商内容。"""

import json
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.providers.claude_agent.live import phase2_checkout_root
from eval.evolve.journey_learning import fingerprint
from eval.evolve.journey_metrics import (
    EXPECTED,
    Row,
    adjudicate,
    allowed_only,
    assess,
    counters,
    dates,
    draft_days,
    overnight,
    scope_result,
)
from eval.v3.cases import ROOT
from scripts.live.fortnight import frozen, recovery, scenario, semantic


def records(file: Path) -> list[Row]:
    return list(map(json.loads, file.read_text(encoding="utf-8").splitlines()))


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("实测记录不一致或证据不全，不可生成通过结论")


def stalls(events: list[Row]) -> list[Row]:
    """在同一轮内计算连续次数。正常空榜与配额拒绝分开，不跨工具或会话。"""
    result: list[Row] = []
    times: list[datetime] = []
    for event in events:
        if event["kind"] != "tool_finished":
            continue
        if (
            event["tool_name"] == "search_places"
            and not event["code"]
            and event["result_empty"]
            and (event["external"] or {}).get("kind") == "quota_exhausted"
        ):
            times.append(datetime.fromisoformat(event["occurred_at"]))
        elif times:
            result.append(
                dict(
                    length=len(times),
                    seconds=round((times[-1] - times[0]).total_seconds(), 2),
                    terminal=False,
                )
            )
            times.clear()
    if times:
        result.append(
            dict(
                length=len(times),
                seconds=round((times[-1] - times[0]).total_seconds(), 2),
                terminal=True,
            )
        )
    return result


def calibrate(streaks: list[Row]) -> int | None:
    """只提名诊断提示。用后面还出现其他工具结果的最长连续段作保守下界。"""
    prior = max((r["length"] for r in streaks if not r["terminal"]), default=0)
    tail = max((r["length"] for r in streaks if r["terminal"]), default=0)
    return prior + 1 if prior and tail > prior else None


def reconcile(folder: Path, ledger: list[Row], rows: list[Row]) -> Row:
    http = [r["http_status"] for r in records(folder / "stage.jsonl") if "http_status" in r]
    chats = [
        r["attributes"]
        for path in folder.glob("**/traces/*/*/*.jsonl")
        for r in records(path)
        if r["name"] == "gen_ai.chat"
    ]
    attempts = [r["request_id"] for r in ledger if r["kind"] == "attempt"]
    settled = [r for r in ledger if r["kind"] == "settled"]
    require(
        len(set(attempts))
        == len(attempts)
        == len(http)
        == len(chats)
        == len(settled)
        == sum(r["requests"] for r in rows)
        and set(http) == {200}
    )
    require(set(attempts) == {r["request_id"] for r in settled})
    require(
        all(
            c["http.response.status_code"] == 200
            and c["travel.response_complete"]
            and c["gen_ai.request.model"] == "deepseek-flash"
            for c in chats
        )
    )
    cost = sum(Decimal(e["charge_cny"]) for e in settled)
    require(cost == sum(Decimal(r["cost"] if "cost" in r else r["cny"]) for r in rows))
    require(all(r["no_orders"] and r["case"] == rows[0]["case"] for r in rows))
    outcome: Counter[str] = Counter()
    attempted: Counter[str] = Counter()
    refused: Counter[str] = Counter()
    api: Counter[str] = Counter()
    for row in rows:
        api.update(row["api"])
    for path in folder.rglob("trace-*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.startswith("TRACE "):
                continue
            event = json.loads(line[6:])
            if event["ev"] == "api_call":
                kinds = event["attempt_kinds"]
                if not kinds and event.get("kind") == "quota_exhausted":
                    refused[event["api"]] += 1
                attempted[event["api"]] += len(kinds)
                for i, kind in enumerate(kinds):
                    if kind == "ok" and (i != len(kinds) - 1 or event.get("status") != 200):
                        kind = "unknown"
                    outcome[f"{event['api']}_{kind}"] += 1
    failed = [
        r.get("reason") or r.get("code")
        for path in folder.rglob("events-*.jsonl")
        for r in records(path)
        if r["kind"] == "failed"
    ]
    return dict(
        case=rows[0]["case"],
        paid_turns=sum(bool(r["requests"]) for r in rows),
        turns=len(rows),
        no_orders=True,
        http_200=len(http),
        complete_spans=len(chats),
        ledger_settled=len(settled),
        cny=str(cost),
        start=ledger[0]["timestamp"],
        end=ledger[-1]["timestamp"],
        ledger_sha256=fingerprint(
            json.dumps(ledger, sort_keys=True, separators=(",", ":")).encode()
        ),
        input_tokens_with_cache=sum(c["gen_ai.usage.input_tokens"] for c in chats),
        output_tokens=sum(c["gen_ai.usage.output_tokens"] for c in chats),
        api_charged=dict(api),
        quota_refusals=dict(refused),
        api_gap={
            k: api[k] - attempted[k]
            for k in api.keys() | attempted.keys()
            if api[k] != attempted[k]
        },
        api_outcome=dict(outcome),
        failed=failed,
    )


def branch(folder: Path, code: str, first: Row, rows: list[Row], prefix: list[Row]) -> Row:
    if prefix:
        result = assess(prefix[-1], rows)
        if code == "fortnight-days-with-dad":
            result["initial_days"] = len(draft_days(prefix[-1]))
            result["same_draft"] = prefix[-1]["draft"] == rows[-1]["draft"]
            draft = rows[-1]["draft"] or {}
            result["displayed_current"] = bool(draft_days(rows[-1])) and any(
                (data := (e.get("presentation") or {}).get("data", {})).get("component")
                == "itinerary"
                and data.get("draft_id") == draft["draft_id"]
                for f in (folder / rows[-1]["arm"]).rglob("events-*.jsonl")
                for e in records(f)
                if e["kind"] == "presentation"
            )
        return result
    if code == "ft-return":
        read, update = rows
        streaks = [
            r
            for row in rows
            for path in (folder / row["arm"]).rglob(f"events-{row['run']}.jsonl")
            for r in stalls(records(path))
        ]
        return dict(
            **counters(rows),
            empty_quota_streaks=streaks,
            suggested_warning=calibrate(streaks),
            read_scope=allowed_only(first, read),
            read_answered=bool(read["answer"] and read["status"] == "completed"),
            followup=dict(
                status=update["status"],
                error=update["error"],
                requests=update["requests"],
                seconds=update["elapsed"],
                api=update["api"],
                attempts=update["searches"],
                preview=update["preview"],
                hotel_tool=[
                    [t[1], t[3], t[5]] for t in update["tools"] if t[0] == "search_hotel_offers"
                ],
                dates=dates(update) == EXPECTED["ft-u03"],
                night_preview=overnight(update),
                new_quotes=len(set(update["fresh"]) & {q["key"] for q in update["quotes"]}),
                draft_days=len(draft_days(update)),
            ),
        )
    require(len(rows) == 1)
    if code.startswith("ft-z"):
        change = (9, 14, 20) if code == "ft-z04" else None
    else:
        file = "fortnight-rescue.json" if code.startswith("ft-r") else "fortnight-prospective.json"
        case = next(
            c for c in json.loads((ROOT / "eval/cases" / file).read_bytes()) if c["id"] == code
        )
        change = None if case["read_only"] else tuple(case["days"])
    return scope_result(first, rows[0], change=change)


def report(home: Path, ledger_file: Path) -> Row:
    cases = {row["id"]: row["sha256"] for row in map(scenario, range(27))}
    require(bool(list(home.glob("*/before"))))
    require(all(m.with_name("after").exists() for m in home.glob("*/before")))
    ledger = records(ledger_file)
    seen: set[str] = set()
    batches: list[Row] = []
    experiments: list[Row] = []
    api: Counter[str] = Counter()
    last = 0
    counts: Counter[str] = Counter()
    for marker in sorted(
        home.glob("*/after"), key=lambda m: int((m.parent / "before").read_text())
    ):
        folder = marker.parent
        lo, hi = int((folder / "before").read_text()), int(marker.read_text())
        require(last <= lo <= hi <= len(ledger))
        last = hi
        if hi == lo:
            continue
        records_for_run = ledger[lo:hi]
        ids = {r["request_id"] for r in records_for_run if r["kind"] == "attempt"}
        require(not seen.intersection(ids))
        seen.update(ids)
        rows = records(folder / "private.jsonl")
        batch = reconcile(folder, records_for_run, rows)
        metadata = folder / "input.jsonl"
        if metadata.exists():
            (manifest,) = records(metadata)
            require(
                manifest["case"] == batch["case"]
                and manifest["case_sha"] == cases.get(batch["case"])
            )
            code = batch["case"]
            if code in EXPECTED:
                body = frozen()
            elif code.startswith("ft-r0"):
                body = recovery()
            elif code.startswith(("ft-z", "ft-p")) or code == "ft-return":
                body = semantic(code.startswith("ft-p"))
            else:
                body = ""
            if body:
                require(fingerprint(body.encode()) == manifest["strategy_sha"])
            batch["case_sha256"] = manifest["case_sha"]
            batch["strategy_sha256"] = manifest["strategy_sha"]
        elif batch["case"] not in ("ft-u02", "ft-u03"):
            require(batch["case"].startswith("fortnight-dev-"))
        batches.append(batch)
        code = rows[0]["case"]
        api.update(batch["api_charged"])
        if code.startswith("fortnight-dev-"):
            continue
        if (
            code not in EXPECTED
            and code != "ft-return"
            and not code.startswith(("ft-z", "ft-r0", "ft-p"))
        ):
            batch["excluded"] = "exploratory"
            continue
        states: dict[str, Row] = dict(
            map(json.loads, (folder / "initial.jsonl").read_text(encoding="utf-8").splitlines())
        )
        shared = [r for r in rows if r["arm"] == "P"]
        arms = "AB" if shared else "ATB"
        if (
            set(arms) != (states.keys() - {"P"})
            or set(arms) != {r["arm"] for r in rows if r["arm"] != "P"}
            or any(not r["requests"] for r in rows)
        ):
            batch["excluded"] = "incomplete"
            if code == "ft-return":
                # 超时中断也保留完整经历两轮的分支，仅作故障诊断，不参与胜负统计。
                batch["diagnostics"] = {}
                for arm in arms:
                    sub = [r for r in rows if r["arm"] == arm]
                    if arm in states and [r["intent"] for r in sub] == [1, 2]:
                        batch["diagnostics"][arm] = branch(folder, code, states[arm], sub, [])
            continue
        require(all(states[a] == states["A"] for a in arms))
        counts[code] += 1
        label = code + "-" + str(counts[code])
        batch["batch"] = label
        result: dict[str, Any] = dict(
            batch=label,
            order=list(dict.fromkeys(r["arm"] for r in rows if r["arm"] != "P")),
            same_start=True,
        )
        for arm in arms:
            subset = [r for r in rows if r["arm"] == arm]
            result[arm] = branch(folder, code, states[arm], subset, shared)
        experiments.append(result)
    require(bool(seen))
    return dict(
        model="deepseek-flash",
        http_200=len(seen),
        cny=str(sum(Decimal(b["cny"]) for b in batches)),
        api=dict(api),
        batches=batches,
        experiments=experiments,
    )


def digest(data: Row) -> str:
    return fingerprint(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


def summarize(data: Row, reviews: Row) -> Row:
    """复核只适用于这次实测。禁止用相同题号复用上批盲评。"""
    require(reviews.get("fingerprint") == digest(data))
    experiments = {p["batch"]: p for p in data["experiments"]}
    require(len(experiments) == len(data["experiments"]))
    reviewed = reviews["results"]
    for batch, checks in reviewed.items():
        require(batch in experiments and set(checks) <= set("ATB"))
        require(all(experiments[batch][k]["structural"] for k in checks))
    output: Row = {}
    for group, read_count in (("z", 3), ("p", 2), ("r", 2)):
        labels = {f"ft-{group}{n:02d}" for n in range(1, 5)}
        pairs = [p for b, p in experiments.items() if b.rsplit("-", 1)[0] in labels]
        repeats = 1 if group == "r" else 2
        require(
            {p["batch"] for p in pairs}
            == {f"{case}-{i + 1}" for case in labels for i in range(repeats)}
        )
        by_type: Row = {}
        for role, group_pairs in (
            ("all", pairs),
            ("read", [p for p in pairs if int(p["batch"].split("-")[1][1:]) <= read_count]),
            ("change", [p for p in pairs if int(p["batch"].split("-")[1][1:]) > read_count]),
        ):
            by_type[role] = adjudicate(group_pairs, reviewed)
        output[group] = by_type
    return output


if __name__ == "__main__":
    import argparse

    from eval.evolve.journey_learning import ARCHIVE

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--archive", action="store_true", help="复核已脱敏归档的评分")
    if parser.parse_args().archive:
        data = summarize(
            json.loads((ARCHIVE / "receipts.json").read_bytes()),
            json.loads((ARCHIVE / "reviews.json").read_bytes()),
        )
    else:
        data = report(
            ROOT / ".cache/trip14",
            phase2_checkout_root(ROOT) / ".cache/model-budget/phase2-deepseek.jsonl",
        )
    print(json.dumps(data, ensure_ascii=False, indent=2))
