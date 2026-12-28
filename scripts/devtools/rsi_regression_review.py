"""P-365 的同题开发回归。只读脱敏逐场记录，可用本机回执和账本交叉复核。"""

import hashlib
import json
import math
from collections import Counter
from decimal import Decimal

from backend.domain.tool_facts import SkillUse
from backend.providers.claude_agent.budget import (
    REGRESSION_BATCH,
    REGRESSION_CAP,
    REGRESSION_START,
    Budget,
    _charges,
)
from backend.providers.claude_agent.live import phase2_checkout_root
from backend.providers.claude_agent.response import cache_totals
from backend.tools.contracts import with_repair_rounds
from eval.core.report import distribution
from eval.evolve.policy import ARCHIVE as ARCHIVE
from eval.evolve.policy import frozen_results, policy
from eval.evolve.stability_target import assess
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT, V3Case
from eval.v3.outcome_score import VERSION
from eval.v3.regression import DIRECTORY, fingerprint
from eval.v3.score import SCORING_VERSION
from scripts.devtools.rsi_history import retired_cases
from scripts.devtools.rsi_outcomes import BATCH, _source, comparison_report
from scripts.devtools.rsi_pairs import Row, compare, counts, verify_source

SKILLS = ARCHIVE.with_name("return12-skills.json")
TIMINGS = ARCHIVE.with_name("return12-turns.json")
REGISTRATION = "75055a310d55460b368b6d3a969774475608696cd4b4e9953fbab13188cf084f"


MINIMUM = dict(success=22, hits=10, stable=8)


def schedule() -> list[tuple[V3Case, int]]:
    rows = _source()["trials"]
    keys = [(r["case_id"], r["repeat"]) for r in rows if r["arm"] == "on"]
    cases = retired_cases({cid for cid, _ in keys})
    if (
        len(keys) != 36
        or len(cases) != 12
        or set(keys) != {(cid, i) for cid in cases for i in (1, 2, 3)}
        or not all(c.seed_id for c in cases.values())
        or len({c.seed_id for c in cases.values()}) != 12
    ):
        raise ValueError("历史脚本或分母错误")
    return [(cases[cid], i) for cid, i in keys]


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
    if not path.is_file():
        raise ValueError(
            "缺少本机 P-365 原始回执。新电脑请去掉 --verify-local，使用仓库中的脱敏归档。"
        )
    if file_hash(path) != REGISTRATION:
        raise ValueError("登记变化")
    registered = json.loads(path.read_bytes())
    batch = schedule()
    if (
        registered["minimum"] != MINIMUM
        or registered["schedule"] != [fingerprint(c, n) for c, n in batch]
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
    if _timings() != [
        dict(
            case_id=row["case_id"],
            repeat=row["repeat"],
            turn_s=[t["latency_s"] for t in row["turns"]],
        )
        for row in raw
    ]:
        raise ValueError("单轮耗时与回执不符")
    if skill_usage(raw) != _skills():
        raise ValueError("Skill 加载次数、场数或版本与回执不符")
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


def archive(*, verify_local: bool = False) -> Row:
    saved: Row = json.loads(frozen_results())
    if (
        summarize(saved["trials"]) != saved["results"]
        or everyday(saved["trials"]) != saved["aggregate"]
        or (verify_local and local() != saved)
    ):
        raise ValueError("逐次复算不符")
    if verify_local:
        source = _source()
        verify_source(BATCH / "trials.jsonl", source["trials_sha256"], source["trials"])
    return saved


def skill_usage(rows: list[Row]) -> Row:
    """同一场可多次加载相同 Skill。只核实加载记录，不能推断单独增益。"""
    usage: Row = {}
    for row in rows:
        seen: set[str] = set()
        for skill in row["skills"]:
            name, version = skill["name"], skill["sha256"]
            entry = usage.setdefault(name, dict(loads=0, sessions=0, sha256=version))
            if entry["sha256"] != version:
                raise ValueError("同批 Skill 版本不一致")
            entry["loads"] += 1
            entry["sessions"] += int(name not in seen)
            seen.add(name)
    return usage


def _skills() -> Row:
    if file_hash(SKILLS) != "c099e4811001333386ed6733495981eae87dcfa0b30a43262846fec06c854420":
        raise ValueError("Skill 回执汇总变化")
    usage: Row = json.loads(SKILLS.read_bytes())
    # P-365 使用不限校验轮数的档位。与工具实际提供的正文比对，不能直接哈希模板。
    frozen = policy()
    for name, item in usage.items():
        recorded = SkillUse.model_validate({"name": name, "sha256": item["sha256"]})
        rendered = with_repair_rounds(frozen.path(recorded.name).read_text(encoding="utf-8"), None)
        if hashlib.sha256(rendered.encode()).hexdigest() != recorded.sha256:
            raise ValueError(f"当前 Skill 正文与 P-365 回执不符：{name}")
    return usage


def latency(items: list[Row]) -> Row:
    """以独立旅程和重复号配对。整场只加总各轮实际等待，忽略夹具准备时间。"""
    expected = {(case.case_id, n) for case, n in schedule()}
    turns: list[float] = []
    sessions: list[float] = []
    for row in items:
        key = (row.get("case_id"), row.get("repeat"))
        values = row.get("turn_s")
        if (
            not isinstance(key[0], str)
            or type(key[1]) is not int
            or key not in expected
            or not isinstance(values, list)
            or not values
            or any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in values)
        ):
            raise ValueError("耗时缺失、无效或重复")
        expected.remove(key)
        turns.extend(values)
        sessions.append(round(sum(values), 3))
    if expected:
        raise ValueError("耗时未覆盖完整批次")
    return dict(turn_s=distribution(turns), session_s=distribution(sessions))


def _timings() -> list[Row]:
    if file_hash(TIMINGS) != "8415558aeec2868f09dee29419a6bce5bd890d7c6277aed90ae7860bd7629be0":
        raise ValueError("单轮耗时摘要变化")
    items: list[Row] = json.loads(TIMINGS.read_bytes())
    return items


def _diagnose(saved: Row) -> Row:
    """离线解释搜索停止、覆盖限制与整程失败。不得把局部成功加回原分数。"""
    from eval.evolve.party_scope import experiment
    from eval.evolve.visit_search import fit

    budgets = {}
    for limit in (5, 6, 10, 20):
        run = fit(max_rounds=limit)
        budgets[str(limit)] = dict(
            rounds=len(run.checkpoints),
            stop=run.stop,
            evaluated=sum(row["evaluated"] for row in run.checkpoints),
            retained=run.checkpoints[-1]["retained"] if run.checkpoints else None,
        )
    wins = saved["results"]["delivered"]["by_case"]["current"]
    failures = [r for r in saved["trials"] if not r["delivered"]]
    missing = {
        r["case_id"]: dict(repeat=r["repeat"], checks=r["failed_checks"])
        for r in failures
        if wins[r["case_id"]] == 2
    }
    return dict(
        visits=dict(
            scope="reflection_replay",
            trials=len(run.train),
            budgets=budgets,
            checkpoints=run.checkpoints,
        ),
        party=experiment()[1],
        remaining=dict(
            two_of_three=missing,
            only_age_failures=[
                [r["case_id"], r["repeat"]]
                for r in failures
                if r["failed_checks"] and set(r["failed_checks"]) <= {"child-ages", "child_ages"}
            ],
        ),
    )


def latest(*, verify_local: bool = False, diagnose: bool = False) -> Row:
    """同一组 12 条完整旅程。事后常规子集单列，门槛不参与计分。"""
    saved = archive(verify_local=verify_local)
    source = _source()
    results = saved["results"]
    data = results["delivered"]
    subset = saved["aggregate"]["trials"]

    def arm(name: str, items: list[Row]) -> Row:
        wins = data["by_case"][name]
        stable = sum(wins[cid] == 3 for cid in subset)
        return dict(
            **data["metrics"][name],
            journeys=len(wins),
            covered=sum(n > 0 for n in wins.values()),
            strict_success=results["strict"]["metrics"][name]["success"],
            regular_subset=dict(
                post_hoc=True,
                journeys=len(subset),
                stable=stable,
                pass_power_3=stable / len(subset),
            ),
            **latency(items),
        )

    target = data["target"]
    report = dict(
        version="P-365",
        scope=saved["scope"],
        original=source["revisions"]["legacy"][:7],
        tree=saved["tree"],
        model=saved["model"],
        delivery=saved["delivery"],
        before=arm("original", [r for r in source["trials"] if r["arm"] == "legacy"]),
        after=arm("current", _timings()),
        minimum=dict(success=MINIMUM["success"], covered=MINIMUM["hits"], stable=MINIMUM["stable"]),
        joint_requirements=target["required"],
        minimum_extra_successes=target["minimum_extra_successes"],
        meets_rates=target["meets_rates"],
        became_stable=data["versus_original"]["became_stable"],
        lost_stability=data["versus_original"]["lost_stability"],
        whole_batch_cost_cny=saved["accounting"]["cost_cny"],
        blocks=saved["blocks"] + target["blocks"],
        versions=saved["versions"],
        skill_usage=_skills(),
    )
    if diagnose:
        report["diagnosis"] = _diagnose(saved)
    return report
