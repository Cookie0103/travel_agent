"""P-360 原始判分和交付判分并列。目标只用于事后计算距离，绝不参与单场判定。"""

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from typing import Any

from eval.evolve.feedback_loop import gate
from eval.evolve.receipt_replay import Events, event_index
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from eval.v3.outcome_score import VERSION, assess
from scripts.devtools.rsi_history import retired_cases
from scripts.devtools.rsi_pairs import BATCHES, EVIDENCE, compare, counts, validate, verify_source

type Row = dict[str, Any]
METRICS = ("pass_at_1", "pass_at_3", "pass_power_3")
TARGET = (70, 83, 67)
ARMS = ("legacy", "off", "on")
SOURCE = EVIDENCE / "monthly/handoff12.json"
ARCHIVE = EVIDENCE / "monthly/rsi-outcomes.json"
BATCH = ROOT / ".cache/p338-paired"
TRANSCRIPTS = "57fb33a0a797d2c98d165ec02f9c4240257b884db2884953d12fa548a8eafbed"


def nearest(n: int, target: tuple[float, ...] = TARGET) -> Row:
    """穷举旅程的 0~3 胜分布，先最小化最大绝对偏差，再最小化总偏差。"""
    if not 1 <= n <= 100 or len(target) != 3:
        raise ValueError("旅程数或目标不合法")

    def choices() -> Iterator[tuple[float, float, tuple[int, ...], tuple[float, ...]]]:
        for stable in range(n + 1):
            for hits in range(stable, n + 1):
                for twice in range(hits - stable + 1):
                    won = hits + 2 * stable + twice
                    rates = (won / (3 * n), hits / n, stable / n)
                    gaps = [
                        abs(rate * 100 - goal) for rate, goal in zip(rates, target, strict=True)
                    ]
                    yield (
                        max(gaps),
                        sum(gaps),
                        (n - hits, hits - stable - twice, twice, stable),
                        rates,
                    )

    worst, _, distribution, rates = min(choices())
    return dict(
        by_wins=list(distribution),
        max_error_pp=round(worst, 4),
        **dict(zip(METRICS, rates, strict=True)),
    )


def _events(arm: str, rows: list[Row], number: int = 338) -> Events:
    if number not in (337, 338, 339):
        raise ValueError("只允许退役的三批旅程")
    batch = BATCH.parent / f"p{number}-paired"
    # 只按模型请求归并会遗漏点击后、模型开始前中止的轮次。按前台完整 run 回执绑定。
    spans: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for path in (batch / arm / "traces").rglob("*.jsonl"):
        for span in map(json.loads, path.read_bytes().splitlines()):
            if span["name"] == "travel.run":
                trace = span["context"]["trace_id"].removeprefix("0x")
                spans[trace].append((span["start_time"], span["attributes"]["travel.run_id"]))
    if set(spans) != {r["trace_id"] for r in rows} or len(spans) != len(rows):
        raise ValueError("前台记录归属错误")
    owners = {}
    for r in rows:
        trace = r["trace_id"]
        times = sorted(spans[trace])
        if len(times) != len(r["turns"]) or len(set(t for t, _ in times)) != len(times):
            raise ValueError("话轮顺序不明确")
        for i, (_, run) in enumerate(times, 1):
            if run in owners:
                raise ValueError("重复的前台运行")
            owners[run] = (trace, i)
    folder = f"p{number}-legacy" if arm == "legacy" else f"p{number}-current"
    return event_index(BATCH.parent / folder / ".cache/sessions", owners)


def _source() -> Row:
    if file_hash(SOURCE) != "9e0a3bc87803c36ac20b1f7478be364b4ec8befd6cb62ccd24ea0bb29a3e4208":
        raise ValueError("原始同批参照变化")
    published: Row = json.loads(SOURCE.read_bytes())
    return published


def retired_outcomes(number: int) -> tuple[list[Row], str]:
    """整批核对实际前台事件、终态与评分。保留旧版本差异，不能跨批充当同一版。"""
    if number not in (337, 338, 339):
        raise ValueError("只允许退役的三批旅程")
    filename, size, _ = BATCHES[number]
    published = (
        _source() if number == 338 else json.loads((EVIDENCE / (filename + ".json")).read_bytes())
    )
    batch = BATCH.parent / f"p{number}-paired"
    path = batch / "trials.jsonl"
    verify_source(path, published["trials_sha256"], published["trials"])
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    validate(rows, set(ARMS), size, set())
    cases = retired_cases({t["case_id"] for t in rows})
    events = {a: _events(a, [r for r in rows if r["arm"] == a], number) for a in ARMS}
    digest = hashlib.sha256()
    details = []
    for row in rows:
        arm, cid = row["arm"], row["case_id"]
        raw = (batch / arm / row["transcript_path"]).read_bytes()
        digest.update(hashlib.sha256(raw).digest())
        dialog, db = raw.decode().rsplit("## 服务器状态\n", 1)
        messages = [s[3:] for s in dialog.splitlines() if s.startswith("用户：")]
        receipts = [events[arm][row["trace_id"], t["index"]] for t in row["turns"]]
        if len(messages) != len(receipts) or any(
            seq[-1].kind != turn["status"] for seq, turn in zip(receipts, row["turns"], strict=True)
        ):
            raise ValueError("执行状态或用户话轮缺失")
        verdict = assess(cases[cid], row, json.loads(db), messages, receipts)
        details.append(
            dict(arm=arm, case_id=cid, repeat=row["repeat"], strict=row["success"], **verdict)
        )
    if number == 338 and digest.hexdigest() != TRANSCRIPTS:
        raise ValueError("开发转录变化")
    return details, digest.hexdigest()


def _audit() -> list[Row]:
    return retired_outcomes(338)[0]


def _delta(before: Row, after: Row) -> Row:
    return {
        k: dict(
            delta_pp=round((after[k] - before[k]) * 100, 4),
            relative_pct=round((after[k] / before[k] - 1) * 100, 4) if before[k] else None,
            distance_from_plus_ten_pp=round((after[k] - before[k]) * 100 - 10, 4),
            distance_from_goal_pp=round(after[k] * 100 - g, 4),
        )
        for k, g in zip(METRICS, TARGET, strict=True)
    }


def summarize(details: list[Row], key: str) -> Row:
    validate([dict(r, success=r[key], first_pass=False) for r in details], set(ARMS), 12, set())
    sequences = {
        a: {
            cid: tuple(
                r[key]
                for r in sorted(details, key=lambda t: t["repeat"])
                if r["case_id"] == cid and r["arm"] == a
            )
            for cid in sorted({r["case_id"] for r in details})
        }
        for a in ARMS
    }
    wins = {a: {cid: sum(seq) for cid, seq in group.items()} for a, group in sequences.items()}
    groups = {a: counts(w) for a, w in wins.items()}
    return dict(
        arms=groups,
        versus_original=_delta(groups["legacy"], groups["on"]),
        versus_disabled=_delta(groups["off"], groups["on"]),
        transitions=compare(wins["legacy"], wins["on"]),
        stability_blocks=gate(sequences["legacy"], sequences["on"]),
        plus_ten_points_ideal_only=nearest(
            len(wins["legacy"]), tuple(groups["legacy"][k] * 100 + 10 for k in METRICS)
        ),
        plus_ten_percent_ideal_only=nearest(
            len(wins["legacy"]), tuple(groups["legacy"][k] * 110 for k in METRICS)
        ),
        added={
            a: dict(
                Counter(
                    r["reason"] for r in details if r["arm"] == a and r[key] and not r["strict"]
                )
            )
            for a in ARMS
        },
    )


def _results(details: list[Row]) -> Row:
    trials = _source()["trials"]
    expected = {(t["arm"], t["case_id"], t["repeat"]): t["success"] for t in trials}
    if len(details) != len(expected) or any(
        d["version"] != VERSION
        or expected.get((d["arm"], d["case_id"], d["repeat"])) is not d["strict"]
        or any(type(d[k]) is not bool for k in ("strict", "delivered", "business"))
        or not d["strict"] <= d["delivered"] <= d["business"]
        for d in details
    ):
        raise ValueError("试次与原判或交付口径不一致")
    return dict(
        reference="P-338",
        scoring=VERSION,
        source_sha256=file_hash(SOURCE),
        transcript_sha256=TRANSCRIPTS,
        goal_pct=list(TARGET),
        ideal_only=nearest(12),
        **{key: summarize(details, key) for key in ("strict", "delivered", "business")},
        registration_required_sensitivity=summarize(
            [
                dict(
                    r,
                    included=r["delivered"]
                    and r["reason"] not in {"dated_visit_verified", "adult_day_trip_and_visit"},
                )
                for r in details
            ],
            "included",
        )["arms"],
        trials=details,
    )


def report() -> Row:
    return _results(_audit())


def _comparison(measured: Row, replay: Row) -> Row:
    if (
        replay["protocol"] != "reused_development_local_replay"
        or replay["full_trial_gains"] is not None
        or "missing_pairs" not in replay["blocks"]
        or replay["decision"] not in {"diagnostic_only", "revert"}
    ):
        raise ValueError("局部回放必须保持离线")
    return dict(**measured, development=replay, blocks=replay["blocks"], decision="offline_only")


ARCHIVE_SHA256 = "5ff043f6d59a942123035eff263810bd4a95f4c520ce320edc7e915883c272e2"


def comparison_report(*, verify_local: bool = False) -> Row:
    if verify_local:
        from scripts.devtools.rsi_feedback import feedback

        return _comparison(report(), feedback())
    raw = ARCHIVE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("交付审计归档摘要不符")
    saved: Row = json.loads(raw)
    if _comparison(_results(saved["trials"]), saved["development"]) != saved:
        raise ValueError("归档的试次与指标或结论不一致")
    return saved


def stability_report(*, verify_local: bool = False) -> Row:
    """主结果只保留首次 RSI 前后的整套系统。封存的同版开关组不进入本表。"""
    from eval.evolve.stability_target import assess as assess_rates
    from eval.evolve.stability_target import requirements

    report = comparison_report(verify_local=verify_local)
    reference, candidate = "legacy", "on"
    rows = sorted(report["trials"], key=lambda r: r["repeat"])
    sources = sorted({r["case_id"] for r in rows})
    pairs = {
        arm: {
            s: tuple(r["delivered"] for r in rows if r["arm"] == arm and r["case_id"] == s)
            for s in sources
        }
        for arm in (reference, candidate)
    }
    before, after = pairs[reference], pairs[candidate]
    measured = report["delivered"]
    history = assess_rates(before, after)
    history.update(
        before=measured["arms"][reference],
        after=measured["arms"][candidate],
        strict_before=report["strict"]["arms"][reference],
        strict_after=report["strict"]["arms"][candidate],
        change_pp={k: measured["versus_original"][k]["delta_pp"] for k in METRICS},
        missing_for_stability={
            k: [i for i, ok in enumerate(after[k], 1) if not ok]
            for k in sources
            if not all(after[k])
        },
        lost_stability=measured["transitions"]["lost_stability"],
        became_stable=measured["transitions"]["became_stable"],
        missing_to_restore_previous_stable=sum(
            3 - sum(after[k]) for k in sources if all(before[k])
        ),
    )
    total, coverage, stable = requirements(30)
    return dict(
        scoring=VERSION,
        reference="P-338",
        baseline="373df69",
        historical_candidate="c6fb38d",
        historical=history,
        new_version=None,
        target_per_30=dict(success=total, covered=coverage, stable=stable),
        decision="offline_only",
        blocks=["missing_pairs"],
    )
