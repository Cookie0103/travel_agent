"""相同模型与策略下，分离预览许可变化和两次采样本身的波动。"""

import argparse
import json

from eval.evolve.stay_replay import probe
from eval.evolve.stay_validation import Row, assess, completion, preview_pair, review_reasons
from eval.evolve.stream import STORE
from eval.evolve.stream_metrics import check_wave, payments, verify_local
from eval.evolve.traffic_mix import credit
from scripts.live.fortnight_report import require
from scripts.live.stream import BUDGET_STOP, INTERRUPTED, task, terms_for


def attribution(rows: list[Row], parent: set[str], candidate: set[str]) -> Row:
    """后验分解。资格新增且确实确认成功才可能来自新路径，不推断个体因果。"""
    changes = {r["input"]["case"]: r for r in rows if r["mode"] == "apply"}
    require(len(changes) == sum(r["mode"] == "apply" for r in rows))
    require((parent | candidate) <= changes.keys())
    wins = {k for k, r in changes.items() if completion(r["B"]) and not completion(r["C"])}
    lost = {k for k, r in changes.items() if completion(r["C"]) and not completion(r["B"])}
    newly, gone = candidate - parent, parent - candidate
    via_card = {k for k in wins if changes[k]["B"].get("confirmed_state")}
    credited = via_card & newly
    return dict(
        new_win_hashes=sorted(changes[k]["input"]["case_sha"] for k in credited),
        prior_previews=len(parent),
        candidate_previews=len(candidate),
        newly_eligible=len(newly),
        lost_eligibility=len(gone),
        wins_on_new_card=len(credited),
        other_wins=len(wins - credited),
        losses_on_removed=len(lost & gone),
        other_losses=len(lost - gone),
    )


def replay(wave: int, rows: list[Row], *, experiment: int) -> Row:
    cases = [task(wave, r["index"]) for r in rows]
    _, candidate, parent = preview_pair(experiment)
    base = probe(cases, terms_for(8), scoped_preview=True, order_scope=parent)
    trial = probe(cases, terms_for(8), scoped_preview=True, order_scope=candidate)
    require(base["hits"] == trial["hits"])
    before, after = set(base["preview"]), set(trial["preview"])
    return dict(
        changes=sum(t["mode"] == "apply" for t in cases),
        before=len(before),
        after=len(after),
        lost=len(before - after),
        safety={k: len(trial[k]) for k in ("miswrite", "reversals", "misleading_preview")},
        # 历史批次没有运行新候选的真实模型臂，严禁合并。
        **(
            {"path": attribution(rows, before, after)}
            if wave == experiment or (experiment != 23 and wave == experiment + 1)
            else {}
        ),
    )


def blockers(study: Row, path: Row, probes: list[Row]) -> list[str]:
    gates = review_reasons(study)
    if not path["wins_on_new_card"]:
        gates.append("no_new_path_win")
    if any(p["lost"] or any(p["safety"].values()) for p in probes):
        gates.append("guard_regression")
    if any(g["changes"]["wins"] <= g["changes"]["losses"] for g in study["groups"].values()):
        gates.append("inconsistent_groups")
    return gates


def repeated(
    first: list[Row], second: list[Row], new_wins: set[str], *, planned: int | None = None
) -> Row:
    """同一旅客只占一个分母，保守净胜要求两次均成功且对照两次均失败。"""
    require(bool(first))
    pairs = []
    for a, b in zip(first, second, strict=True):
        require(a["input"]["case_sha"] == b["input"]["case_sha"] and a["mode"] == b["mode"])
        require(a["order"] == b["order"][::-1] and a["policy_inputs"] == b["policy_inputs"])
        if a["mode"] == "apply":
            pairs.append((a, b))
    require(len({a["input"]["case_sha"] for a, b in pairs}) == len(pairs) > 0)
    if planned is None:
        planned = len(pairs)
    require(planned >= len(pairs))
    out: Row = {"n": len(pairs), "planned": planned, "missing": planned - len(pairs)}

    def counts(a: Row, b: Row, key: str) -> int:
        return int(completion(a[key])) + int(completion(b[key]))

    out["new_card_both"] = sum(
        a["input"]["case_sha"] in new_wins
        and counts(a, b, "B") == 2
        and counts(a, b, "C") == 0
        and all(r["B"].get("confirmed_state") is True for r in (a, b))
        for a, b in pairs
    )
    for arm, other in (("B", "C"), ("C", "B")):
        out[arm] = dict(
            both=sum(counts(a, b, arm) == 2 for a, b in pairs),
            once=sum(counts(a, b, arm) == 1 for a, b in pairs),
            exclusive_both=sum(
                counts(a, b, arm) == 2 and counts(a, b, other) == 0 for a, b in pairs
            ),
            both_with_nights=sum(
                counts(a, b, arm) == 2 and a[arm]["numbers"] and b[arm]["numbers"] for a, b in pairs
            ),
            # 只计两轮均在耐心阈值内、晚数正确的合规交付。折减一次，不能当成实测转化率。
            assumed_retained_pct={
                sec: round(
                    100
                    * sum(min(credit(r[arm], sec, 0.8, True) for r in (a, b)) for a, b in pairs)
                    / planned,
                    2,
                )
                for sec in (8, 10, 15)
            },
        )
    return out


def repeat_study(
    start: int, waves: dict[int, list[Row]], probes: dict[int, Row], studies: dict[int, Row]
) -> Row:
    new_wins = set(probes[start]["path"]["new_win_hashes"]) & set(
        probes[start + 1]["path"]["new_win_hashes"]
    )
    cohorts, _, _ = preview_pair(start)

    def matched(group: int | None = None) -> Row:
        planned = 18 if group is None else 6
        indices = [
            i
            for i in range(24)
            if (group is None or i // 8 == group) and task(start, i)["mode"] == "apply"
        ]
        require(len(indices) == planned)
        shared = [i for i in indices if not any((w, i) in INTERRUPTED for w in (start, start + 1))]

        def rows(w: int) -> list[Row]:
            return [r for r in waves[w] if r["index"] in shared]

        result = repeated(rows(start), rows(start + 1), new_wins, planned=planned)
        require(result["n"] == len(shared))
        return result

    stable = matched()
    require(stable["new_card_both"] == len(new_wins))
    groups = {k: matched(i) for i, k in enumerate(cohorts)}
    require(sum(g["new_card_both"] for g in groups.values()) == len(new_wins))
    return dict(
        repeat=stable,
        groups=groups,
        repeat_target=stable["B"]["both"] >= 10
        and all(
            g["B"]["exclusive_both"] > g["C"]["exclusive_both"] + g["missing"]
            for g in groups.values()
        )
        and all(not studies[w]["changes"]["losses"] for w in (start, start + 1)),
        new_path_in_all_groups=all(g["new_card_both"] > 0 for g in groups.values()),
    )


def night_disagreements(rows: list[Row], audit: list[Row]) -> list[Row]:
    """独立晚数复核只提示分歧，不修改冻结的判分，也不放宽合规终态。"""
    by_key = {(a["index"], a["arm"]): a for a in audit}
    require(len(by_key) == len(audit) == 2 * len(rows))
    disputed = []
    for r in rows:
        for key in "BC":
            receipt = by_key.get((r["index"], key))
            require(receipt is not None and receipt["mode"] == r["mode"])
            if r["mode"] != "apply" or not completion(r[key]):
                continue
            assert receipt is not None
            require(
                receipt["compliant_write"]
                and receipt["confirmed"] == (r[key]["visitor"] == "confirmed")
            )
            if r[key]["numbers"] != receipt["nights"]:
                disputed.append(
                    dict(
                        index=r["index"],
                        arm=key,
                        primary=r[key]["numbers"],
                        audit=receipt["nights"],
                    )
                )
    return disputed


def report(*, verified: bool = False) -> Row:
    waves = {
        w: json.loads((STORE / f"wave-{w}.json").read_bytes()) for w in (20, 21, 23, 24, 25, 26, 27)
    }
    for w in (20, 21):
        check_wave(w, waves[w])
    studies = {w: assess(w, waves[w]) for w in range(23, 28)}
    stopped, idx = BUDGET_STOP
    incidents = [
        json.loads((STORE / f"interruption-{w}-{i}.json").read_bytes())
        for w, i in sorted(INTERRUPTED)
        if w in studies
    ]
    require(waves[24][idx]["mode"] == task(stopped, idx)["mode"] == "keep")
    probes = {}
    reasons = {}
    repeats = {}
    for start, end in ((23, 23), (24, 25), (26, 27)):
        tests = {w: replay(w, rows, experiment=start) for w, rows in waves.items() if w <= end}
        probes[start] = tests
        for w in range(start, end + 1):
            reasons[w] = blockers(studies[w], tests[w]["path"], list(tests.values()))
        if start != end:
            repeats[start] = repeat_study(start, waves, tests, studies)
    out: Row = dict(
        probes=probes,
        studies=studies,
        blocked_by=reasons,
        repeats=repeats,
        payments=payments({w: waves[w] for w in studies}, incidents),
        incomplete=incidents,
        night_disagreements={
            w: night_disagreements(waves[w], json.loads((STORE / f"audit-{w}.json").read_bytes()))
            for w in studies
        },
        live_users=False,
        deploy=False,
    )
    if verified:
        out["local"] = verify_local(out, range(23, 28))
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--verify-local", action="store_true")
    print(
        json.dumps(report(verified=parser.parse_args().verify_local), ensure_ascii=False, indent=2)
    )
