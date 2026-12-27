"""P-365 的同题开发回归。只读脱敏逐场记录，可用本机回执和账本交叉复核。"""

import json
from collections import Counter
from decimal import Decimal

from backend.providers.claude_agent.budget import (
    REGRESSION_BATCH,
    REGRESSION_CAP,
    REGRESSION_START,
    Budget,
    _charges,
)
from backend.providers.claude_agent.live import phase2_checkout_root
from backend.providers.claude_agent.response import cache_totals
from eval.evolve.stability_target import assess
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from eval.v3.outcome_score import VERSION
from eval.v3.regression import DIRECTORY, fingerprint
from eval.v3.score import SCORING_VERSION
from scripts.devtools.rsi_outcomes import comparison_report
from scripts.devtools.rsi_pairs import EVIDENCE, Row, compare, counts
from scripts.live.rsi_regression import schedule

ARCHIVE = EVIDENCE / "monthly/return12.json"
REGISTRATION = "75055a310d55460b368b6d3a969774475608696cd4b4e9953fbab13188cf084f"


def summarize(rows: list[Row]) -> Row:
    history = comparison_report()["trials"]
    order = [(r["case_id"], r["repeat"]) for r in history if r["arm"] == "on"]
    if len(order) != 36 or [(r["case_id"], r["repeat"]) for r in rows] != order:
        raise ValueError("已知题三次顺序或分母变化")
    if any(type(r[k]) is not bool for r in rows for k in ("strict", "delivered")) or any(
        r["strict"] and not r["delivered"] for r in rows
    ):
        raise ValueError("无效交付记录")
    ids = sorted({cid for cid, _ in order})
    systems = {
        "original": [r for r in history if r["arm"] == "legacy"],
        "previous": [r for r in history if r["arm"] == "on"],
        "current": rows,
    }
    result: Row = {}
    for name in ("strict", "delivered"):
        groups = {
            version: {
                cid: [
                    r[name] for r in sorted(items, key=lambda t: t["repeat"]) if r["case_id"] == cid
                ]
                for cid in ids
            }
            for version, items in systems.items()
        }
        wins = {
            version: {cid: sum(triple) for cid, triple in tasks.items()}
            for version, tasks in groups.items()
        }
        result[name] = dict(
            metrics={version: counts(tally) for version, tally in wins.items()},
            by_case=wins,
            versus_original=compare(wins["original"], wins["current"]),
            versus_previous=compare(wins["previous"], wins["current"]),
            target=assess(groups["original"], groups["current"]),
        )
    return result


def everyday(rows: list[Row]) -> Row:
    """分母仅由测前已有的题库标签确定。选择报告范围发生在本批进行中。"""
    tasks = schedule()
    if any(c.difficulty is None for c, _ in tasks):
        raise ValueError("未标难度的题不能擅自归类")
    keep = sorted({c.case_id for c, _ in tasks if c.difficulty in {"routine", "moderate"}})
    expected = [(c.case_id, n) for c, n in tasks]
    if (
        [(r["case_id"], r["repeat"]) for r in rows] != expected
        or not keep
        or any(type(r["delivered"]) is not bool for r in rows)
    ):
        raise ValueError("原批次不完整或判分缺失")
    triples = {cid: [r["delivered"] for r in rows if r["case_id"] == cid] for cid in keep}
    stable = sum(all(t) for t in triples.values())
    return dict(
        scope="known_cases_post_hoc",
        levels=["routine", "moderate"],
        journeys=len(keep),
        sessions=3 * len(keep),
        stable=stable,
        pass_power_3=stable / len(keep),
        trials=triples,
    )


def _ledger_costs() -> list[Decimal]:
    root = phase2_checkout_root(ROOT) / ".cache"
    ledger = Budget(
        root / "model-budget/phase2-deepseek.jsonl",
        root / "m02-protocol/ledger.jsonl",
        Decimal(0),
        phase2=True,
    )
    # 先预占后结算。重复及无效记录由 Budget.entries 拒绝，不读取模型凭据。
    amounts = [v for _, v in _charges(ledger.entries(), phase2=True).values()]
    if sum(amounts[:42834]) != REGRESSION_START:
        raise ValueError("批次起点变化")
    return amounts[42834:]


def local() -> Row:
    path = DIRECTORY / "registration.json"
    if file_hash(path) != REGISTRATION:
        raise ValueError("登记变化")
    registered = json.loads(path.read_bytes())
    batch = schedule()
    if (
        registered["schedule"] != [fingerprint(c, n) for c, n in batch]
        or len(list(DIRECTORY.glob("*.result"))) != 36
        or len(list(DIRECTORY.glob("*.started"))) != 36
    ):
        raise ValueError("脚本变化或记录不完整")
    log = [json.loads(line) for line in (DIRECTORY / "paid.jsonl").read_bytes().splitlines()]
    recorded = [t for t in log if "trial" in t]
    http = Counter(str(t["http_status"]) for t in log if "http_status" in t)
    costs = _ledger_costs()
    total = REGRESSION_START
    nreq = 0
    details = []
    raw = []
    for i, ((case, n), receipt) in enumerate(zip(batch, recorded, strict=True)):
        out = DIRECTORY / f"{i:02d}.result"
        row = json.loads(out.read_bytes())
        start = nreq
        nreq += row["requests"]
        amount = Decimal(row["cost_cny"])
        total += amount
        decision = row["delivery_v1"]
        if (
            not (DIRECTORY / f"{i:02d}.started").is_file()
            or receipt
            != dict(
                stage=REGRESSION_BATCH,
                planned=36,
                trial=f"{REGRESSION_BATCH}:{case.case_id}:{n}",
                infra=row["infra_error"] is not None,
            )
            or row["case_id"] != case.case_id
            or row["repeat"] != n
            or row["paid_stage"] != REGRESSION_BATCH
            or row["scoring_version"] != SCORING_VERSION
            or decision["version"] != VERSION
            or total > REGRESSION_CAP
            or nreq > len(costs)
            or start >= nreq
            or sum(costs[start:nreq]) != amount
            or Decimal(row["ledger_after"]) != total
        ):
            raise ValueError("登记、付费回执、账本或判分不符")
        details.append(
            dict(
                case_id=case.case_id,
                repeat=n,
                strict=row["success"],
                delivered=decision["delivered"],
                reason=decision["reason"],
                hotel_receipts=row["hotel_receipts"],
                failed_checks=[
                    c["id"] for c in row["checks"] if c["tier"] == "hard" and c["outcome"] != "pass"
                ],
                cost_cny=row["cost_cny"],
                requests=row["requests"],
                result_sha256=file_hash(out),
                transcript_sha256=file_hash(DIRECTORY / row["transcript_path"]),
            )
        )
        raw.append(row)
    target = summarize(details)
    subset = everyday(details)
    choice = DIRECTORY / "scope.json"
    if file_hash(
        choice
    ) != "685f5a410d0e56155057d1a67f5e9894838295761f16db212b51cccf6c1ec350" or json.loads(
        choice.read_bytes()
    )["ids"] != sorted(subset["trials"]):
        raise ValueError("简化范围变化")
    stops = sum(
        r["memory_max_tokens_stops"] + r["party_observation"]["max_tokens_stops"] for r in raw
    )
    missing = sum(
        r["memory_missing_stop_reason"] + r["party_observation"]["missing_stop_reason"] for r in raw
    )
    return dict(
        scope="known_journey_regression",
        registration_sha256=REGISTRATION,
        head=registered["head"],
        tree=registered["tree"],
        versions=registered["versions"],
        model=registered["model"],
        max_output=registered["max_output"],
        delivery=VERSION,
        trials=details,
        results=target,
        aggregate=subset,
        scope_selection=json.loads(choice.read_bytes()),
        accounting=dict(
            requests=nreq,
            http=dict(http),
            start=str(REGRESSION_START),
            end=str(total),
            cost_cny=str(total - REGRESSION_START),
            cap_cny=str(REGRESSION_CAP - REGRESSION_START),
            foreground_cache=cache_totals(r["cache"] for r in raw)
            if all(r["cache"] for r in raw)
            else None,
            request_discrepancies=sum(
                r["requests"] != r["memory_requests"] + r["party_observation"]["observed_requests"]
                for r in raw
            ),
            max_tokens=stops,
            missing_stop=missing,
            memory_gaps=sum(
                bool(r["memory_unavailable"]) or r["memory_expected"] != r["memory_responses"]
                for r in raw
            ),
            hotel_receipts=sum(r["hotel_receipts"] for r in raw),
            infra=sum(r["infra_error"] is not None for r in raw),
        ),
        blocks=["known_cases_only", "paid_batch_closed"],
    )


def report(*, verify_local: bool = False) -> Row:
    if file_hash(ARCHIVE) != "ce17d1d87351fd22fe99eb637188c26623691b68881e67bb86eabff40b948d01":
        raise ValueError("开发回归归档变化")
    saved: Row = json.loads(ARCHIVE.read_bytes())
    if (
        summarize(saved["trials"]) != saved["results"]
        or everyday(saved["trials"]) != saved["aggregate"]
        or (verify_local and local() != saved)
    ):
        raise ValueError("逐次复算不符")
    return dict(
        **saved["aggregate"],
        model=saved["model"],
        delivery=saved["delivery"],
        whole_batch_cost_cny=saved["accounting"]["cost_cny"],
        blocks=saved["blocks"],
    )
