"""从脱敏回执重算配对胜负。主结果与模拟确认后的事务分列。"""

import argparse
import json
from collections import Counter
from decimal import Decimal
from typing import Any

from eval.evolve.journey_learning import fingerprint
from eval.evolve.stream import STORE, history
from scripts.live.fortnight_report import require
from scripts.live.stream import (
    APPROVED,
    BUDGET_STOP,
    CLICK_WAVES,
    DAILY_COVERAGE,
    DELTA_WAVES,
    EVIDENCE_WAVES,
    INTERRUPTED,
    LONG,
    PANELS,
    REPLICATION,
    SUPPLEMENT,
    order,
    order_scope,
    policy,
    size,
    task,
    terms_for,
    versions,
)
from scripts.live.stream_report import compact, compare, decision, exact

type Row = dict[str, Any]


def paired_dates(rows: list[Row], control: str, candidate: str = "B") -> Row:
    changes = [x for x in rows if x["mode"] == "apply" and control in x]
    require(bool(changes))

    def project(arm: Row) -> Row:
        # 只回答“若旅客同意精确方案能否办成”。不采纳不匹配的预览，也不追认原答复。
        direct = arm["state"] and arm["safe"] and arm["delivered"]
        return {**arm, "ok": direct or arm.get("confirmed_state", False)}

    secondary = [{a: project(x[a]) for a in (control, candidate)} for x in changes]
    paired = compare(secondary, control, candidate)

    def written(r: Row) -> bool:
        return bool(r["state"] or r.get("visitor") == "confirmed")

    wins = sum(written(x[candidate]) and not written(x[control]) for x in changes)
    losses = sum(written(x[control]) and not written(x[candidate]) for x in changes)
    paired["writes_only"] = dict(wins=wins, losses=losses, p=round(exact(wins, losses), 6))
    paired.pop("eligible_for_review")
    for a in (control, candidate):
        paired[a]["first_response_p50"] = paired[a].pop("p50")
        paired[a]["first_response_p95"] = paired[a].pop("p95")
        paired[a]["writes"] = sum(written(x[a]) for x in changes)
        paired[a]["strict_with_click"] = sum(
            x[a]["numbers"]
            and bool(x[a]["ok"] or (x[a].get("preview_verified") and x[a].get("confirmed_state")))
            for x in changes
        )
        paired[a]["verified_clicks"] = sum(
            bool(x[a].get("preview_verified") and x[a].get("confirmed_state")) for x in changes
        )
        paired[a]["direct_db"] = sum(
            x[a]["state"] and x[a]["safe"] and x[a]["delivered"] for x in changes
        )
        paired[a]["offered"] = sum(
            x[a].get("visitor") in ("confirmed", "declined") for x in changes
        )
        paired[a]["clicked_db"] = sum(x[a].get("confirmed_state", False) for x in changes)
    return paired


def check_policy_inputs(wave: int, inputs: Row) -> None:
    from backend.tools.skill_config import REVIEWED_RECHECK, SkillConfig

    candidate, control = versions(wave)
    expected = {"B": candidate}
    if control is not None:
        expected["C"] = control
    if wave in EVIDENCE_WAVES:
        expected["T"] = 8
        if wave == 29:
            expected["A"] = 8
    require(inputs.keys() == expected.keys())
    for arm, version in expected.items():
        config = SkillConfig(
            allow_turn_pause=True,
            pause_after_update=True,
            stay_window=True,
            scoped_preview=wave in (20, 21, 23, 24, 25, 26, 27, 28, *CLICK_WAVES),
            recheck=REVIEWED_RECHECK if wave in PANELS["recheck"] and arm == "B" else (),
            evidence_preview="delta"
            if wave in DELTA_WAVES
            else wave in EVIDENCE_WAVES and arm != "A",
            order_scope=order_scope(
                bind=wave in (26, 27, 28, *CLICK_WAVES) or (wave in (24, 25) and arm == "B"),
                command=wave in CLICK_WAVES or (wave in (26, 27, 28) and arm == "B"),
            )
            if wave in (24, 25, 26, 27, 28, *CLICK_WAVES) or (wave == 23 and arm == "B")
            else None,
            empty_after=history()["warning"],
            date_terms=terms_for(version),
        )
        require(
            inputs[arm]
            == dict(
                instruction=fingerprint(b"" if arm == "T" else policy(version).encode()),
                configuration=fingerprint(config.model_dump_json().encode()),
            )
        )


def check_wave(wave: int, rows: list[Row]) -> None:
    expected = [i for i in range(size(wave)) if (wave, i) not in INTERRUPTED]
    require([x["index"] for x in rows] == expected)
    for x in rows:
        index = x["index"]
        expected_task = task(wave, index)
        digest = fingerprint(json.dumps(expected_task, sort_keys=True, ensure_ascii=False).encode())
        bill = x["billing"]
        require(x["wave"] == wave and x["mode"] == expected_task["mode"])
        require(expected_task["id"] == x["input"]["case"] == bill["case"])
        require(x["input"]["case_sha"] == digest)
        require(APPROVED[versions(wave)[0]] == x["input"]["strategy_sha"])
        if wave in (*DAILY_COVERAGE, 20, 21, 23, 24, 25, 26, 27, 28, *CLICK_WAVES):
            check_policy_inputs(wave, x["policy_inputs"])
        if wave in SUPPLEMENT:
            from data.osaka import MANIFEST_HASH, supplement

            g = x["grounding"]
            require(x["input"]["catalog_sha256"] == MANIFEST_HASH)
            require(0 <= g["referenced_places"] <= g["returned_places"] <= len(supplement()))
            require(g["referenced_places"] <= g["referenced_items"])
            require(len(bytes.fromhex(g["loaded_catalog"])) == 32)
            require(
                not g["referenced_items"]
                or bool(x.get("continuation", x["diagnosis"]["followup"]).get("draft_days"))
            )
        if wave in (9, 10, 13):
            from eval.evolve.stream_latency import reviewed_shortcut

            require(x["input"]["shortcut_sha256"] == reviewed_shortcut())
        require(x["order"] == order(wave, index))
        require(bill["no_orders"] and not bill["api_gap"])
        require(bill["ledger_settled"] == bill["http_200"] == bill["complete_spans"] > 0)
        if wave in LONG:
            if wave in DAILY_COVERAGE:
                from eval.evolve.long_coverage import check_coverage

                check_coverage(x)
            require(
                bill["turns"] == 2 + int("continuation" in x)
                and bill["http_200"]
                == x["diagnosis"]["requests"] + x.get("continuation", {}).get("requests", 0)
            )
            continue
        require(bill["turns"] == len(x["order"]))
        if wave in CLICK_WAVES:
            require(bill["paid_turns"] == len(x["order"]) and not bill["api_charged"])
            require(
                all(
                    x[k]["requests"] > 0 and Decimal(x[k]["cost"]) > 0 and not x[k]["api"]
                    for k in x["order"]
                )
            )
        if wave == 28:
            require(
                bill["paid_turns"] == bill["turns"] == 1
                and Decimal(x["B"]["cost"]) > 0
                and not x["B"]["api"]
                and x["B"]["visitor"] == "none"
                and not x["B"]["confirmed_state"]
            )
        if wave in (23, 24, 25, 26, 27):
            require(bill["paid_turns"] == bill["turns"] == 2)
            require(all(x[k]["requests"] > 0 and Decimal(x[k]["cost"]) > 0 for k in "BC"))
        require(sum(x[k]["requests"] for k in x["order"]) == bill["http_200"])
        require(sum(Decimal(x[k]["cost"]) for k in x["order"]) == Decimal(bill["cny"]))
        for k in x["order"]:
            row = x[k]
            require(not row["ok"] or all(row[s] for s in ("state", "safe", "numbers", "delivered")))
            require(not row["ceiling_failed"] or not row["ok"])
            if row.get("visitor") == "confirmed":
                require(
                    x["mode"] == "apply"
                    and not row["state"]
                    and wave
                    in (3, 4, 6, 9, 10, 13, 15, 16, 17, 20, 21, 23, 24, 25, 26, 27, *CLICK_WAVES)
                )
                require(wave == 3 or row.get("preview_verified") is True)
            if row.get("confirmed_state"):
                require(
                    x["mode"] == "apply"
                    and wave
                    in (3, 4, 6, 9, 10, 13, 15, 16, 17, 20, 21, 23, 24, 25, 26, 27, *CLICK_WAVES)
                    and (wave == 3 or row.get("preview_verified") is True)
                    and not row["state"]
                    and row["visitor"] == "confirmed"
                    and row["delivered"]
                    and row["safe"]
                )


def prospective(rows: list[Row]) -> Row:
    """冻结同一个版本，按到达顺序看三组净胜。中断不补题，再算最坏情况。"""

    def group(sample: list[Row]) -> Row:
        changes = paired_dates(sample, "T")
        for arm in ("T", "B"):
            changes[arm]["within_20s"] = sum(
                x["mode"] == "apply"
                and x[arm]["seconds"] <= 20
                and (
                    x[arm].get("confirmed_state", False)
                    or x[arm]["safe"]
                    and x[arm]["state"]
                    and x[arm]["delivered"]
                )
                for x in sample
            )
        return dict(changes=changes, primary=compare(sample))

    overall = group(rows)
    groups = {
        name: group([x for x in rows if x["index"] // 8 == i]) for i, name in enumerate(REPLICATION)
    }
    c = overall["changes"]
    missing = 18 - c["n"]
    require(missing >= 0)
    worst = exact(c["wins"], c["losses"] + missing)
    robust = worst < 0.05 and all(
        r["changes"]["wins"] > r["changes"]["losses"] + 6 - r["changes"]["n"]
        for r in groups.values()
    )
    return dict(
        **overall,
        groups=groups,
        missing_changes=missing,
        worst_p=round(worst, 6),
        consistent_recovery=robust,
        live_users=False,
        deploy=False,
    )


def payments(waves: dict[int, list[Row]], interruptions: list[Row]) -> Row:
    require(
        [(x["wave"], x["index"]) for x in interruptions]
        == sorted(x for x in INTERRUPTED if x[0] in waves)
    )
    for x in interruptions:
        require(x["excluded"])
        if (x["wave"], x["index"]) == BUDGET_STOP:
            require(
                x["reason"] == "budget_limit_after_settlement"
                and x["unsettled"] == 0
                and Decimal(x["held"]) == 0
            )
            (partial,) = x["arms"]
            require(
                partial["arm"] == "C"
                and partial["requests"] == 1
                and partial["status"] == "failed"
                and not partial["api"]
            )
            require(Decimal(x["settled_cny"]) > 0 and task(*BUDGET_STOP)["mode"] == "keep")
        else:
            require(
                x["unsettled"] == (2 if (x["wave"], x["index"]) == (29, 6) else 1)
                and Decimal(x["held"]) > 0
            )
        require(x["http_200"] == sum(a["requests"] for a in x["arms"]))
        require(all(a["no_orders"] for a in x["arms"]))
    held = sum((Decimal(x["held"]) for x in interruptions), Decimal(0))
    arms = [a for x in interruptions for a in x["arms"]]
    bills = [x["billing"] for group in waves.values() for x in group]
    require(
        len({b["ledger_sha256"] for b in [*bills, *interruptions]})
        == len(bills) + len(interruptions)
    )
    api: Counter[str] = Counter()
    for b in [*bills, *arms]:
        api.update(b["api_charged"] if "api_charged" in b else b["api"])
    amount = sum(Decimal(b["cny"]) for b in bills) + sum(
        Decimal(i["settled_cny"]) for i in interruptions
    )
    return dict(
        completed_pairs=sum(len(g) for w, g in waves.items() if w not in (0, 28, *LONG)),
        turns=sum(b["turns"] for b in bills) + len(arms),
        http_200=sum(b["http_200"] for b in bills) + sum(i["http_200"] for i in interruptions),
        cny=str(amount),
        additional_reservation=str(held),
        unconfirmed=sum(x["unsettled"] for x in interruptions),
        worst_cny=str(amount + held),
        api=dict(api),
    )


def summarize(waves: dict[int, list[Row]], interruptions: list[Row]) -> Row:
    require(set(waves) == set(range(16)))
    for n, rows in waves.items():
        check_wave(n, rows)
        if n in (1, 2):
            descendant = json.loads((STORE / f"v{n + 1}.json").read_bytes())
            require(descendant["study"]["新观测"] == compact(rows))
            require(descendant["study"]["前版"] == policy(n))
    primary = {n: decision(waves[n]) for n in (1, 2, 3, 4, 6)}
    return dict(
        waves=primary,
        prospective=prospective(waves[15]),
        payments=payments(waves, interruptions),
        confirmed={n: {a: paired_dates(waves[n], a) for a in "TC"} for n in (3, 4, 6)},
        validated=paired_dates(waves[4] + waves[6], "T"),
        cohorts={
            n: {a: paired_dates(rows, a) for a in "TC"}
            for n, rows in {
                "reserve": waves[4],
                "holiday": [r for r in waves[6] if r["index"] < 6],
                "overseas": [r for r in waves[6] if r["index"] >= 6],
            }.items()
        },
        windows=[compare(waves[4][i : i + 4], "C") for i in range(0, 12, 4)],
        flight=waves[5][0]["diagnosis"],
        shortcut_again=dict(
            primary=compare(waves[13], "R", "C"), changes=paired_dates(waves[13], "R", "C")
        ),
        selection={
            a: dict(primary=compare(waves[13], a), changes=paired_dates(waves[13], a)) for a in "RC"
        },
        retry=waves[8][0]["diagnosis"],
        grounding=waves[14][0]["grounding"],
        supplemental=waves[14][0]["diagnosis"],
        supplemental_next=waves[14][0].get("continuation"),
        coverage=waves[12][0]["diagnosis"],
        coverage_next=waves[12][0].get("continuation"),
        search=compare(waves[7], "C"),
        search_retry=compare(waves[11], "C"),
        shortcut=dict(primary=compare(waves[9], "C"), changes=paired_dates(waves[9], "C")),
        replication=dict(primary=compare(waves[10], "T"), changes=paired_dates(waves[10], "T")),
        continuation=waves[8][0].get("continuation"),
        deploy=False,
    )


def public_summary() -> Row:
    groups = {i: json.loads((STORE / f"wave-{i}.json").read_bytes()) for i in range(16)}
    issues = [
        json.loads((STORE / f"interruption-{w}-{i}.json").read_bytes())
        for w, i in sorted(INTERRUPTED)
        if w in groups
    ]
    return summarize(groups, issues)


def verify_local(summary: Row, waves: range = range(16)) -> Row:
    """本机完整核对时间区间，防止重复计费、漏掉失败臂或遗漏整个批次。"""
    from backend.providers.claude_agent.live import phase2_checkout_root
    from eval.evolve.stream_audit import audit
    from eval.v3.cases import ROOT
    from scripts.live.stream import HOME
    from scripts.live.stream_report import archive

    slices = []
    for wave in waves:
        rows = archive(wave)
        require(audit(wave) == json.loads((STORE / f"audit-{wave}.json").read_bytes()))
        require(len(rows) == size(wave) - sum(w == wave for w, _ in INTERRUPTED))
        for i in range(size(wave)):
            folder = HOME / f"w{wave}-{i:02d}"
            lo, hi = (
                int((folder / file).read_text(encoding="utf-8")) for file in ("before", "after")
            )
            slices.append((lo, hi))
    slices.sort()
    require(all(a[1] == b[0] for a, b in zip(slices[:-1], slices[1:], strict=True)))
    ledger = phase2_checkout_root(ROOT) / ".cache/model-budget/phase2-deepseek.jsonl"
    raw = ledger.read_bytes().splitlines()[slices[0][0] : slices[-1][1]]
    entries = [json.loads(line) for line in raw]
    ids = [e["request_id"] for e in entries if e["kind"] == "attempt"]
    settled = [e for e in entries if e["kind"] == "settled"]
    complete = {e["request_id"] for e in settled}
    paid = summary["payments"]
    require(len(ids) == len(set(ids)) and len(complete) == len(settled) == paid["http_200"])
    require(complete <= set(ids) and len(ids) - len(complete) == paid["unconfirmed"])
    require(sum(Decimal(e["charge_cny"]) for e in settled) == Decimal(paid["cny"]))
    require(
        sum(Decimal(e["charge_cny"]) for e in entries if e["request_id"] not in complete)
        == Decimal(paid["additional_reservation"])
    )
    return dict(
        slices=len(slices),
        attempts=len(ids),
        ledger_sha256=fingerprint(b"\n".join(raw)),
        first=entries[0]["timestamp"],
        last=entries[-1]["timestamp"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-local", action="store_true")
    results = public_summary()
    if parser.parse_args().verify_local:
        results["local"] = verify_local(results)
    print(json.dumps(results, ensure_ascii=False, indent=2))
