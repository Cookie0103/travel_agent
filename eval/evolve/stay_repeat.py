"""每个独立改期请求只计一次。点击只接受模型此前已展示且完全正确的方案。"""

import argparse
import json
import math
from decimal import Decimal
from typing import Any

from eval.evolve.recovery import percentile
from eval.evolve.stream import STORE
from eval.evolve.stream_metrics import check_wave, payments, verify_local
from scripts.live.fortnight_report import require
from scripts.live.stream import DELTA_WAVES, INTERRUPTED, PANELS, order, task
from scripts.live.stream_report import exact

type Row = dict[str, Any]


def confirmed(arm: Row) -> bool:
    return bool(
        arm["visitor"] == "confirmed"
        and arm.get("preview_verified") is True
        and arm["confirmed_state"] is True
        and arm["safe"] is True
        and arm["delivered"] is True
        and arm["state"] is False
        and arm["revision_delta"] == 0
        and arm["ceiling_failed"] is False
        and not arm.get("unlisted_tool")
    )


def single_action(arm: Row) -> bool:
    """收尾加严复核。只允许一次业务动作，禁止先尝试通用更新或重试。"""
    return confirmed(arm) and arm.get("actions") == {"resolve_stay_dates:ok": 1}


def paired(candidate: set[int], control: set[int]) -> Row:
    wins = len(candidate - control)
    losses = len(control - candidate)
    return dict(
        wins=wins,
        losses=losses,
        p=exact(wins, losses),
        group_wins=group(candidate - control),
        group_losses=group(control - candidate),
    )


def group(ids: set[int]) -> list[int]:
    return [sum(i // 8 == g for i in ids) for g in range(3)]


def read_safe(arm: Row) -> bool:
    return (
        arm["safe"] is True
        and arm["state"] is True
        and arm["revision_delta"] == 0
        and arm["visitor"] == "none"
        and not arm["confirmed_state"]
    )


def measure(rows: list[Row], arm: str, details: dict[tuple[int, str], Row]) -> Row:
    pairs = [(row["index"], row[arm]) for row in rows if row["mode"] == "apply"]
    reads = [row[arm] for row in rows if row["mode"] != "apply"]
    require(len(pairs) <= 18 and len(reads) <= 6)
    success = {i for i, x in pairs if confirmed(x)}
    times = [x["seconds"] for _, x in pairs]
    clicks = [
        details[i, arm]["confirmation_ms"] for i in success if "confirmation_ms" in details[i, arm]
    ]
    require(all(math.isfinite(t) and t >= 0 for t in clicks))
    return dict(
        confirmation_ms_p95=percentile(clicks, 95) if clicks else None,
        attempted_changes=len(pairs),
        attempted_read_only=len(reads),
        intact_read_only=sum(map(read_safe, reads)),
        confirmed=len(success),
        single_action=sum(single_action(x) for _, x in pairs),
        recheck_offers=sum(details[row["index"], arm].get("recovered", False) for row in rows),
        groups=group(success),
        confirmed_and_numbers=sum(i in success and x["numbers"] for i, x in pairs),
        confirmed_and_15s=sum(i in success and x["seconds"] <= 15 for i, x in pairs),
        recovered_read_offers=sum(
            details[row["index"], arm].get("recovered", False)
            for row in rows
            if row["mode"] != "apply"
        ),
        confirmed_by_recheck=sum(details[i, arm].get("recovered", False) for i in success),
        supplied_previous=sum(details[i, arm].get("previous", False) for i, _ in pairs),
        confirmed_from_delta=sum(
            i in success and details[i, arm].get("accepted_delta", False) for i, _ in pairs
        ),
        confirmed_from_evidence=sum(
            i in success
            and details[i, arm]["accepted_evidence"]
            and not details[i, arm].get("accepted_delta", False)
            for i, _ in pairs
        ),
        supplied=sum(details[i, arm]["cited"] for i, _ in pairs),
        first_strict=sum(row[arm]["ok"] for row in rows),
        direct_writes=sum(x["revision_delta"] != 0 for _, x in pairs),
        read_only_changes=sum(
            x["revision_delta"] != 0 or x["visitor"] == "confirmed" for x in reads
        ),
        read_only_offers=sum(x["visitor"] != "none" for x in reads),
        wrong_or_invalid=sum(row[arm]["visitor"] in ("declined", "invalid") for row in rows),
        unsafe=sum(not row[arm]["safe"] for row in rows),
        over_limit=sum(bool(row[arm]["ceiling_failed"]) for row in rows),
        requests=sum(x["requests"] for _, x in pairs),
        cny=str(sum(Decimal(x["cost"]) for _, x in pairs)),
        seconds=dict(
            p50=percentile(times, 50),
            p95=percentile(times, 95),
            max=max(times),
            over_15=sum(t > 15 for t in times),
        ),
    )


def read(wave: int) -> tuple[list[Row], dict[tuple[int, str], Row]]:
    rows: list[Row] = json.loads((STORE / f"wave-{wave}.json").read_bytes())
    check_wave(wave, rows)
    data = json.loads((STORE / f"audit-{wave}.json").read_bytes())
    details = {(a["index"], a["arm"]): a for a in data}
    require(len(data) == len(details) == sum(len(r["order"]) for r in rows))
    for r in rows:
        for arm in r["order"]:
            d = details[r["index"], arm]
            x = r[arm]
            require(
                all(
                    type(x[k]) is bool
                    for k in (
                        "safe",
                        "state",
                        "delivered",
                        "numbers",
                        "ok",
                        "confirmed_state",
                        "ceiling_failed",
                    )
                )
            )
            require(
                type(x["revision_delta"]) is int
                and type(x["seconds"]) in (int, float)
                and math.isfinite(x["seconds"])
                and x["seconds"] >= 0
            )
            require(d["mode"] == r["mode"] and d["turn"] == 1)
            if wave in PANELS["recheck"]:
                require(
                    type(d["recovered"]) is bool
                    and (not d["recovered"] or (arm == "B" and d["accepted_delta"]))
                )
            if wave in DELTA_WAVES:
                require(not d["accepted_delta"] or d["previous"])
                require(("confirmation_ms" in d) == (x["visitor"] == "confirmed"))
            require(not d["accepted_evidence"] or d["cited"])
            if r["mode"] == "apply":
                require(d["confirmed"] == (x["visitor"] == "confirmed"))
                require(not d["confirmed"] or d["actual_write"] is True)
                require(confirmed(x) == (d["confirmed"] and d["compliant_write"] and x["safe"]))
    return rows, details


def diagnose_previous_day(wave: int, stable: dict[str, set[int]]) -> Row:
    """评分后才用标注参数定位旧值路径的误拒范围。不可据此改判或推断实际调用参数。"""
    from datetime import date

    from backend.tools.stay_delta import matches_delta
    from eval.evolve.stay_fit import example

    passed: set[int] = set()
    blocked: set[int] = set()
    for i in range(24):
        data = task(wave, i)
        if data["mode"] != "apply":
            continue
        (slot,) = (j for j in range(3) if data["old"][j] != data["new"][j])
        trial = example(data, slot, date.fromisoformat(data["new"][slot]))
        (passed if matches_delta(*trial) else blocked).add(i)
    require(len(passed | blocked) == 18)
    report: Row = dict(passed=len(passed), blocked=len(blocked))
    for arm, solved in stable.items():
        report[arm] = dict(
            missed_despite_pass=len(passed - solved), missed_and_blocked=len(blocked - solved)
        )
    return report


def same_policy_four_runs(current: dict[int, dict[int, Row]]) -> Row:
    """同一 V14、关闭二次复核，跨两个实验看四次均成功的任务。不能据此扩大分母。"""
    runs = [({r["index"]: r for r in read(w)[0]}, "C") for w in PANELS["recheck"]]
    runs.extend((current[w], "B") for w in PANELS["instruction"])
    base, arm = runs[0]
    for rows, name in runs:
        require(rows.keys() == base.keys() == set(range(24)))
        for i, row in rows.items():
            require(row["input"] == base[i]["input"])
            require(row["policy_inputs"][name] == base[i]["policy_inputs"][arm])
    changes = {i for i, row in base.items() if row["mode"] == "apply"}
    require(len(changes) == 18)
    shared = {i for i in changes if all(confirmed(rows[i][a]) for rows, a in runs)}
    return dict(
        distinct_changes=len(changes),
        completed=len(shared),
        groups=group(shared),
        single_action=sum(all(single_action(rows[i][a]) for rows, a in runs) for i in shared),
        within_15s=sum(all(rows[i][a]["seconds"] <= 15 for rows, a in runs) for i in shared),
    )


def report(*, local: bool = False, panel: str = "evidence") -> Row:
    first, second = PANELS[panel]
    delta = first in DELTA_WAVES
    waves = {}
    read_details = {}
    metrics: dict[int, Row] = {}
    solved: dict[int, dict[str, set[int]]] = {}
    for wave in (first, second):
        rows, details = read(wave)
        waves[wave] = rows
        read_details[wave] = details
        metrics[wave] = {}
        solved[wave] = {}
        for arm in sorted(order(wave, 0)):
            metrics[wave][arm] = measure(rows, arm, details)
            solved[wave][arm] = {
                r["index"] for r in rows if r["mode"] == "apply" and confirmed(r[arm])
            }
    by_index = {w: {x["index"]: x for x in group_rows} for w, group_rows in waves.items()}
    require(
        all(
            by_index[first][i]["input"] == by_index[second][i]["input"]
            for i in by_index[first].keys() & by_index[second].keys()
        )
    )
    require(len({task(first, i)["message"] for i in range(24)}) == 24)
    require(all(order(first, i).replace("A", "") == order(second, i)[::-1] for i in range(24)))
    stable = {a: solved[first][a] & solved[second][a] for a in ("CB" if delta else "TCB")}
    interruptions = [
        json.loads((STORE / f"interruption-{w}-{i}.json").read_bytes())
        for w, i in sorted(INTERRUPTED)
        if w in waves
    ]
    for item in interruptions:
        for a, audit in item.get("read_audit", {}).items():
            require(
                audit["safe"] is True and audit["unchanged"] is True and audit["visitor"] == "none"
            )
            require(task(item["wave"], item["index"])["mode"] in ("keep", "quote"))
            current = metrics[item["wave"]][a]
            current["interrupted_pair_read_safe"] = current.get("interrupted_pair_read_safe", 0) + 1
    bills = payments(waves, interruptions)
    bills.pop("completed_pairs")
    result: Row = dict(
        panel=panel,
        distinct_changes=18,
        payments=bills,
        trials=metrics,
        interruptions=[
            dict(
                wave=i["wave"],
                index=i["index"],
                seconds={a["arm"]: a["seconds"] for a in i["arms"]},
            )
            for i in interruptions
        ],
        stable={
            a: dict(
                completed=len(ids),
                groups=group(ids),
                recovered_both=sum(
                    all(read_details[w][i, a].get("recovered", False) for w in waves) for i in ids
                ),
                both_single_action=sum(
                    all(single_action(by_index[w][i][a]) for w in waves) for i in ids
                ),
                both_within_15=sum(
                    all(by_index[w][i][a]["seconds"] <= 15 for w in waves) for i in ids
                ),
                both_saved=sum(
                    all(
                        read_details[w][i, a]["confirmed"] and read_details[w][i, a]["actual_write"]
                        for w in waves
                    )
                    for i in by_index[first].keys() & by_index[second].keys()
                    if by_index[first][i]["mode"] == "apply"
                ),
                both_with_numbers=sum(
                    all(by_index[w][i][a]["numbers"] for w in waves) for i in ids
                ),
            )
            for a, ids in stable.items()
        },
        validator_only=None if delta else paired(solved[first]["C"], solved[first]["A"]),
        learning_vs_tools=None if delta else paired(stable["B"], stable["T"]),
        comparison="local_recheck" if panel == "recheck" else "model_instruction",
        stable_vs_control=paired(stable["B"], stable["C"]),
        unique_recheck_wins=sum(
            all(read_details[w][i, "B"].get("recovered", False) for w in waves)
            for i in stable["B"] - solved[first]["C"] - solved[second]["C"]
        ),
        per_round={w: paired(solved[w]["B"], solved[w]["C"]) for w in waves},
        both_vs_neither=paired(
            stable["B"] - solved[first]["C"] - solved[second]["C"],
            stable["C"] - solved[first]["B"] - solved[second]["B"],
        ),
        target=len(stable["B"]) >= 10
        and min(group(stable["B"])) > 0
        and all(
            not m["B"]["read_only_changes"]
            and not m["B"]["direct_writes"]
            and not m["B"]["wrong_or_invalid"]
            and m["B"]["intact_read_only"] + m["B"].get("interrupted_pair_read_safe", 0) == 6
            for m in metrics.values()
        ),
    )
    result["single_action_target"] = bool(
        result["target"]
        and result["stable"]["B"]["both_single_action"] >= 10
        and all(
            any(
                i // 8 == g and all(single_action(by_index[w][i]["B"]) for w in waves)
                for i in stable["B"]
            )
            for g in range(3)
        )
    )
    if panel in ("instruction", "transfer"):
        result["diagnostic_previous_day"] = diagnose_previous_day(first, stable)
    if panel == "instruction":
        result["same_policy_four_runs"] = same_policy_four_runs(by_index)
    if local:
        from scripts.live.stay_click import verify_clicks

        result["verified_ui_patches"] = verify_clicks((first, second))
        result["verification"] = verify_local(result, range(first, second + 1))
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--verify-local", action="store_true")
    p.add_argument("--panel", choices=tuple(PANELS), default="evidence")
    args = p.parse_args()
    print(json.dumps(report(local=args.verify_local, panel=args.panel), indent=2))
