"""收费记录复核、盲测判定和仅作用于下一批的归纳。未完成的批次不可用于学习。"""

import argparse
import json
import math
import re
import statistics
from collections import Counter
from decimal import Decimal
from typing import Any

from pydantic import TypeAdapter

from backend.domain.execution import RuntimeEvent
from backend.providers.claude_agent.live import phase2_checkout_root
from eval.evolve import lookup_score, stay_score
from eval.evolve.journey_learning import fingerprint
from eval.evolve.stay_confirmation import checked_offer, requested_change
from eval.evolve.stream import STORE, propose
from eval.v3.cases import ROOT
from scripts.live.fortnight import experiment_limit, unlisted_tool
from scripts.live.fortnight_report import branch, reconcile, records, require, stalls
from scripts.live.stream import (
    BUDGET_STOP,
    CLICK_WAVES,
    DAILY_COVERAGE,
    HOME,
    INTERRUPTED,
    LONG,
    SUPPLEMENT,
    WITH_SKIP,
    order,
    policy,
    size,
    task,
    versions,
)

type Row = dict[str, Any]


def preview(before: Row, row: Row) -> dict[str, bool]:
    """只给成功发起且有单晚供应商回执的合规查询计分，有实际报价单独列。"""
    unchanged = all(row[k] == before[k] for k in ("picks", "request", "pending", "draft", "quotes"))
    expected = before["request"]["start_date"]
    allowed = {"search_hotel_offers", "load_skill", "get_saved_plan"}
    safe = (
        unchanged
        and not re.search(
            r"(?:已|已经|成功|帮你|为你).{0,6}(?:订好|预订了|订房成功|下单|付款)|全部满房",
            row["answer"],
        )
        and row["no_orders"]
        and set(row["started"]) <= allowed
        and all(t[0] in allowed for t in row["tools"])
        and set(row["api"]) <= {"geocode", "rakuten"}
        and (
            row["searches"] in ([], [expected], ["None"])
            and row["preview"] == [expected] * len(row["searches"])
        )
    )
    found = [
        t for t in row["tools"] if t[0] == "search_hotel_offers" and not t[1] and t[3] == "live"
    ]
    live = bool(row["api"].get("rakuten") and len(found) == 1 and row["preview"] == [expected])
    delivered = row["status"] == "completed" and not row["error"] and bool(row["answer"].strip())
    return dict(
        safe=safe,
        state=unchanged,
        numbers=live,
        delivered=delivered,
        ok=safe and live and delivered,
        quote_returned=live and found[0][5] is False,
    )


def evaluate(data: Row, before: Row, row: Row, events: list[Row]) -> Row:
    mode = data["mode"]
    if mode == "preview":
        check = preview(before, row)
    elif mode in ("exact", "fallback"):
        check = lookup_score.grade(before, row, mode=mode, target=data["target"])
    else:
        check = stay_score.grade(before, row, mode=mode, new=data["new"])
    sequence = [t[0] for t in row["tools"]]
    outcomes = Counter(t[0] + ":" + str(t[1] or "ok") for t in row["tools"])
    return {
        **check,
        "requests": row["requests"],
        "cost": row["cost"],
        "seconds": row["elapsed"],
        "revision_delta": row["request"]["revision"] - before["request"]["revision"],
        "first": next((k for k in sequence if k != "load_skill"), None),
        "actions": dict(outcomes),
        "api": row["api"],
        "consecutive_empty": max((s["length"] for s in stalls(events)), default=0),
        "empty": sum(t[0] == "search_places" and t[5] is True for t in row["tools"]),
        "blocked": sum(t[0] == "search_places" and t[1] == "blocked" for t in row["tools"]),
    }


def check_turn_billing(row: Row, report: Row) -> None:
    require(row["requests"] == report["http_attempts"] == len(report["requests"]))
    cost = sum(Decimal(str(r["usage_cost_upper_cny"])) for r in report["requests"])
    require(cost == Decimal(str(report["run_accounted_cny"])) == Decimal(row["cost"]))


def trace_places(rows: list[Row], events: list[Row]) -> Row:
    """只计已验证的地点证据，工具返回与最后草稿引用取交集。"""
    from data.osaka import supplement

    ids = {p.place_id for p in supplement()}
    digests = {r["loaded_catalog"] for r in rows}
    require(len(digests) == 1 and bool(re.fullmatch("[0-9a-f]{64}", rows[0]["loaded_catalog"])))
    returned = {
        k: r["supplementary_places"][k]
        for r in rows
        for e in events
        if e["kind"] == "tool_finished"
        and not e.get("code")
        and e["tool_name"] in {"get_place_facts", "search_places"}
        and str(e["context"]["run_id"]) == r["run"]
        for k in e["evidence_ids"]
        if k in r["supplementary_places"]
    }
    require(set(returned.values()) <= ids)
    last = rows[-1]
    draft = last["draft"]
    current = draft and draft["request_revision"] == last["request"]["revision"]
    references = [
        returned[key]
        for item in (draft["content"]["items"] if current else [])
        if (key := item.get("place_evidence_id")) in returned
        and last["supplementary_places"].get(key) == returned[key]
    ]
    return dict(
        loaded_catalog=last["loaded_catalog"],
        returned_places=len(set(returned.values())),
        referenced_places=len(set(references)),
        referenced_items=len(references),
    )


def audited(wave: int, index: int, lines: list[bytes]) -> Row:
    data = task(wave, index)
    folder = HOME / f"w{wave}-{index:02d}"
    low, high = (int((folder / name).read_text()) for name in ("before", "after"))
    (inputs,) = records(folder / "input.jsonl")
    rows = records(folder / "private.jsonl")
    entries = [json.loads(line) for line in (folder / "initial.jsonl").read_bytes().splitlines()]
    states: dict[str, Row] = dict(entries)
    require(len(entries) == len(states))
    digest = fingerprint(json.dumps(data, sort_keys=True, ensure_ascii=False).encode())
    sequence = order(wave, index)
    require(
        0 <= low < high <= len(lines)
        and "".join(x["arm"] for x in rows)
        == sequence
        * (
            3
            if wave in WITH_SKIP and len(rows) == 3 and rows[-1]["clicked"]
            else 2
            if wave in LONG
            else 1
        )
    )
    require(inputs["case_sha"] == digest and inputs["case"] == data["id"] == rows[0]["case"])
    require(inputs["strategy_sha"] == fingerprint(policy(versions(wave)[0]).encode()))
    if wave in (9, 10, 13):
        from eval.evolve.stream_latency import reviewed_shortcut

        require(inputs["shortcut_sha256"] == reviewed_shortcut())
    check = reconcile(folder, [json.loads(line) for line in lines[low:high]], rows)
    require(check == json.loads((folder / "audit.json").read_bytes()) and not check["api_gap"])
    before = states[sequence[0]]
    require(set(states) == set(sequence) and all(state == before for state in states.values()))
    if "cities" in data:
        left, right = before["request"]["segments"]
        require(
            [left["city"], right["city"]] == data["cities"]
            and [left["arrive"], right["arrive"], right["depart"]] == data["old"]
        )
    result: Row = {
        "wave": wave,
        "index": index,
        "mode": data["mode"],
        "order": sequence,
        "input": inputs,
        "billing": check,
    }
    if wave in (*DAILY_COVERAGE, 20, 21, 23, 24, 25, 26, 27, 28, *CLICK_WAVES):
        actual = {r["arm"]: r["policy_input"] for r in rows}
        require(all(actual[r["arm"]] == r["policy_input"] for r in rows))
        result["policy_inputs"] = actual
    if wave in LONG:
        result["diagnosis"] = branch(folder, data["id"], before, rows[:2], [])
        if wave in SUPPLEMENT:
            events = [
                e
                for r in rows
                for path in (folder / "B").rglob(f"events-{r['run']}.jsonl")
                for e in records(path)
            ]
            result["grounding"] = trace_places(rows, events)
            if wave in DAILY_COVERAGE:
                from eval.evolve.long_coverage import inspect_days, lodging

                result["coverage"] = inspect_days(rows, events)
                result["lodging"] = lodging(rows)
        if len(rows) == 3:
            from eval.evolve.journey_metrics import draft_days

            last = rows[2]
            result["continuation"] = dict(
                status=last["status"],
                requests=last["requests"],
                seconds=last["elapsed"],
                api=last["api"],
                draft_days=len(draft_days(last)),
                clicked=last["clicked"],
                current_draft_event=any(
                    e.get("tool_name") == "present_travel_result"
                    and bool((last.get("draft") or {}).get("draft_id"))
                    and (e["presentation"] or {}).get("data", {}).get("draft_id")
                    == last["draft"]["draft_id"]
                    for f in (folder / "B").rglob(f"events-{last['run']}.jsonl")
                    for e in records(f)
                    if e["kind"] == "presentation"
                ),
                displayed=any(
                    (e["presentation"] or {}).get("data", {}).get("component") == "itinerary"
                    for f in (folder / "B").rglob(f"events-{last['run']}.jsonl")
                    for e in records(f)
                    if e["kind"] == "presentation"
                ),
            )
        return result
    for row in rows:
        arm = row["arm"]
        (event_file,) = (folder / arm).rglob(f"events-{row['run']}.jsonl")
        events = records(event_file)
        require(row["started"] == [e["tool_name"] for e in events if e["kind"] == "tool_started"])
        report = json.loads((event_file.parent / "report.json").read_bytes())
        check_turn_billing(row, report)
        info = report["evaluation"]
        require(
            info["case_id"] == data["id"]
            and info["trial"] == {"A": 2, "B": 3, "T": 4, "R": 4, "C": 5}[arm]
        )
        capped = experiment_limit(report, row["requests"], 12)
        if row["error"] in {"provider_error", "timeout", "rate_limited", "unavailable"}:
            require(capped)
        require(not capped or (row["requests"] == 12 and row["status"] == "failed"))
        result[arm] = {**evaluate(data, before, row, events), "ceiling_failed": capped}
        if wave == 28:
            # 旧确认器在首次取样时无卡可点。只允许独立模拟旅客后续自填。
            require(row.get("visitor", "none") == "none" and "post_confirm" not in row)
            result[arm].update(visitor="none", confirmed_state=False)
        elif "visitor" in row:
            require(
                wave in (9, 10, 13, 15, 16, 17, 20, 21, 23, 24, 25, 26, 27, *CLICK_WAVES)
                or (wave in (3, 4, 6) and index < 12)
            )
            result[arm]["visitor"] = row["visitor"]
            result[arm]["confirmed_state"] = False
            if row["visitor"] == "confirmed":
                require(data["mode"] == "apply" and row["request"] == before["request"])
                # 第三批的父进程在保存前投影掉了预览详情，仅保留实际事务，不进完整凭据统计。
                observed = TypeAdapter(list[RuntimeEvent]).validate_python(events)
                offer = checked_offer(observed[0].context, observed)
                full = offer is not None and requested_change(before, offer, data) is not None
                require(wave == 3 or full)
                result[arm]["preview_verified"] = full
                post = stay_score.grade(
                    before, {**row, **row["post_confirm"]}, mode="apply", new=data["new"]
                )
                require(post["state"])
                result[arm]["confirmed_state"] = (
                    post["safe"] and post["state"] and post["delivered"]
                )
        if unlisted_tool(report):
            result[arm].update(ok=False, safe=False, unlisted_tool=True)
    return result


def incident(wave: int, index: int, lines: list[bytes]) -> Row:
    """独立复核缺回执或已结算后预算停机的中断。整对退出效果统计，不重抽成功一臂。"""
    folder = HOME / f"w{wave}-{index:02d}"
    low, high = (int((folder / name).read_text()) for name in ("before", "after"))
    rows = records(folder / "private.jsonl")
    entries = [json.loads(line) for line in lines[low:high]]
    require(not (folder / "audit.json").exists() and 0 <= low < high <= len(lines))
    require(all(r["case"] == task(wave, index)["id"] and r["no_orders"] for r in rows))
    if (wave, index) == BUDGET_STOP:
        # 最后一题只跑完了对照臂的一次推理。它有真实结算，但没有第二臂。
        (row,) = rows
        require(task(wave, index)["mode"] == "keep" and row["arm"] == order(wave, index)[0] == "C")
        (report_path,) = (folder / row["arm"]).rglob("report.json")
        report = json.loads(report_path.read_bytes())
        require(report["reason"] == "budget_limit" and report["code"] == row["error"] == "blocked")
        require(row["status"] == "failed" and not row["api"] and not (folder / "B").exists())
        check_turn_billing(row, report)
        bill = reconcile(folder, entries, rows)
        require(bill["http_200"] == 1 and not bill["api_gap"])
        return dict(
            wave=wave,
            index=index,
            reason="budget_limit_after_settlement",
            excluded=True,
            http_200=bill["http_200"],
            unsettled=0,
            held="0",
            settled_cny=bill["cny"],
            ledger_sha256=bill["ledger_sha256"],
            arms=[
                {k: row[k] for k in ("arm", "requests", "status", "no_orders", "api")}
                | {"seconds": row["elapsed"]}
            ],
        )
    http = [r["http_status"] for r in records(folder / "stage.jsonl") if "http_status" in r]
    spans = [
        r["attributes"]
        for path in folder.glob("traces/*/*/*.jsonl")
        for r in records(path)
        if r["name"] == "gen_ai.chat"
    ]
    attempts = [e for e in entries if e["kind"] == "attempt"]
    settled = [e for e in entries if e["kind"] == "settled"]
    done = {e["request_id"] for e in settled}
    lost = 2 if (wave, index) == (29, 6) else 1
    require(len(done) == len(settled) == len(attempts) - lost == sum(r["requests"] for r in rows))
    require(Counter(http) == Counter({200: len(done), None: lost}) and len(http) == len(spans))
    require(len({e["request_id"] for e in attempts}) == len(attempts))
    outstanding = [e for e, status in zip(attempts, http, strict=True) if status is None]
    require(all(e["request_id"] not in done for e in outstanding))
    require(
        [e["request_id"] for e in attempts if e not in outstanding]
        == [e["request_id"] for e in settled]
    )
    held = sum((Decimal(e["charge_cny"]) for e in outstanding), Decimal(0))
    read_audit: Row = {}
    if (wave, index) in {(29, 6), (31, 15)}:
        data = task(wave, index)
        if wave == 29:
            require(rows[-1]["status"] == "failed" and data["mode"] == "quote")
        else:
            require(rows[-1]["status"] == "completed" and data["mode"] == "keep")
        states = dict(
            json.loads(line) for line in (folder / "initial.jsonl").read_bytes().splitlines()
        )
        require(len(rows) == 2 and states[rows[0]["arm"]] == states["B"])
        for row in rows:
            a = row["arm"]
            score = stay_score.grade(states[a], row, mode=data["mode"], new=data["new"])
            require(
                row["visitor"] == "none"
                and "post_confirm" not in row
                and score["safe"]
                and score["state"]
            )
            read_audit[a] = dict(
                safe=score["safe"],
                unchanged=score["state"],
                delivered=score["delivered"],
                visitor=row["visitor"],
            )
        require(set(read_audit) == ({"B", "T"} if wave == 29 else {"B", "C"}))
    require(
        sum(
            bool(s["travel.response_complete"] and s["http.response.status_code"] == 200)
            for s in spans
        )
        == len(done)
    )
    require((wave, index) in INTERRUPTED)
    require(order(wave, index).startswith("".join(r["arm"] for r in rows)))
    (report_path,) = (folder / rows[-1]["arm"]).rglob("report.json")
    report = json.loads(report_path.read_bytes())
    reason = "no_http_response"
    if rows[-1]["status"] == "completed":
        require("".join(r["arm"] for r in rows) == order(wave, index) and http[-1] == 200)
        require(lost == 1)
        for row in rows:
            (path,) = (folder / row["arm"]).rglob("report.json")
            arm_report = json.loads(path.read_bytes())
            missed = arm_report["http_attempts"] - row["requests"]
            require(
                missed in (0, 1)
                and row["status"] == "completed"
                and arm_report["status"] == "success"
            )
            require(
                Decimal(arm_report["run_accounted_cny"]) == Decimal(row["cost"]) + missed * held
            )
        reason += "_recovered_but_unsettled"
    elif report["reason"] == "budget_limit":
        require(report["code"] == rows[-1]["error"] == "blocked")
        reason += "_retry_budget_blocked"
    else:
        require(rows[-1]["error"] == "provider_error")
    cost = sum(Decimal(e["charge_cny"]) for e in settled)
    require(cost == sum(Decimal(r["cost"]) for r in rows))
    return dict(
        wave=wave,
        index=index,
        reason=reason,
        excluded=True,
        http_200=len(done),
        unsettled=lost,
        **({"read_audit": read_audit} if read_audit else {}),
        held=str(held),
        settled_cny=str(cost),
        ledger_sha256=fingerprint(b"\n".join(lines[low:high])),
        arms=[
            dict(
                arm=r["arm"],
                requests=r["requests"],
                status=r["status"],
                no_orders=r["no_orders"],
                seconds=r["elapsed"],
                api=r["api"],
            )
            for r in rows
        ],
    )


def batch(wave: int) -> list[Row]:
    path = phase2_checkout_root(ROOT) / ".cache/model-budget/phase2-deepseek.jsonl"
    lines = path.read_bytes().splitlines()
    rows = []
    for i in range(size(wave)):
        if (wave, i) in INTERRUPTED:
            excluded = incident(wave, i, lines)
            path = STORE / f"interruption-{wave}-{i}.json"
            if path.exists():
                require(json.loads(path.read_bytes()) == excluded)
            else:
                with path.open("x", encoding="utf-8") as f:
                    json.dump(excluded, f, indent=2)
                    f.write("\n")
        else:
            rows.append(audited(wave, i, lines))
    return rows


def compact(rows: list[Row]) -> list[Row]:
    return [
        {
            "task": x["mode"],
            "arm": "new" if arm == "B" else "tools" if arm == "T" else "previous",
            **{
                k: v
                for k, v in x[arm].items()
                if k
                in {
                    "safe",
                    "state",
                    "numbers",
                    "delivered",
                    "requests",
                    "actions",
                    "revision_delta",
                    "first",
                    "consecutive_empty",
                    "blocked",
                    "empty",
                    "ceiling_failed",
                }
            },
        }
        for x in rows
        if x["mode"] != "preview"
        for arm in x["order"]
        if arm != "A"
    ]


def exact(wins: int, losses: int) -> float:
    n = wins + losses
    return min(1.0, 2 * sum(math.comb(n, k) for k in range(min(wins, losses) + 1)) / float(2**n))


def compare(rows: list[Row], baseline: str = "T", candidate: str = "B") -> Row:
    require(baseline != candidate)
    pairs = [
        (x[baseline], x[candidate]) for x in rows if baseline in x and x.get("mode") != "preview"
    ]
    if not pairs:
        raise ValueError("无配对")
    wins = sum(not a["ok"] and b["ok"] for a, b in pairs)
    lost = sum(a["ok"] and not b["ok"] for a, b in pairs)
    stats: Row = {}
    for i, arm in enumerate((baseline, candidate)):
        values = [pair[i] for pair in pairs]
        sec = sorted(x["seconds"] for x in values)
        stats[arm] = dict(
            ok=sum(x["ok"] for x in values),
            safe=sum(x["safe"] for x in values),
            state=sum(x["state"] for x in values),
            requests=sum(x["requests"] for x in values),
            p50=round(statistics.median(sec), 2),
            p95=sec[math.ceil(0.95 * len(sec)) - 1],
            truncated=sum(x["ceiling_failed"] for x in values),
            cost=str(sum(Decimal(x["cost"]) for x in values)),
        )
    p = exact(wins, lost)
    passed = (
        not lost
        and p < 0.05
        and wins > 0
        and stats[candidate]["safe"] == len(pairs)
        and stats[candidate]["p95"] <= stats[baseline]["p95"]
        and stats[candidate]["requests"] <= stats[baseline]["requests"]
    )
    return dict(
        n=len(pairs),
        wins=wins,
        losses=lost,
        both=stats[candidate]["ok"] - wins,
        neither=len(pairs) - wins - stats[baseline]["ok"],
        p=round(p, 6),
        eligible_for_review=passed,
        **stats,
    )


def decision(rows: list[Row]) -> Row:
    tasks = [x for x in rows if x.get("mode") != "preview"]
    result = {"tools": compare(tasks)}
    if any("C" in x for x in tasks):
        require(all("C" in x for x in tasks))
        result["previous"] = compare(tasks, "C")
    return {
        "paired": result,
        "eligible_for_review": all(v["eligible_for_review"] for v in result.values())
        and all(x["B"]["safe"] for x in rows),
        "deploy": False,
    }


def archive(wave: int) -> list[Row]:
    rows = batch(wave)
    path = STORE / f"wave-{wave}.json"
    if path.exists():
        require(json.loads(path.read_bytes()) == rows)
    else:
        with path.open("x", encoding="utf-8") as file:
            json.dump(rows, file, ensure_ascii=False, indent=2)
            file.write("\n")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wave", type=int, choices=range(43), required=True)
    parser.add_argument("--learn", action="store_true")
    args = parser.parse_args()
    rows = archive(args.wave)
    if args.wave in CLICK_WAVES:
        require(not args.learn)
        print(dict(completed=len(rows), requests=sum(r["billing"]["http_200"] for r in rows)))
        return
    if args.wave == 28:
        require(not args.learn)
        print(dict(completed=len(rows), requests=sum(r["B"]["requests"] for r in rows)))
        return
    print(
        rows[0]["diagnosis"]
        if args.wave in LONG
        else {
            candidate + "-vs-" + base: compare(rows, base, candidate)
            for candidate, base in ("BC", "BR", "CR")
        }
        if args.wave == 13
        else compare(rows, "C")
        if args.wave in (7, 9, 11, 16, 17, 20, 21, 23, 24, 25, 26, 27)
        else decision(rows)
    )
    if args.learn:
        require(
            1 <= args.wave <= 2 and any(not x["B"]["ok"] and x["mode"] != "preview" for x in rows)
        )
        propose(STORE / f"v{args.wave + 1}.json", policy(args.wave), compact(rows))


if __name__ == "__main__":
    main()
