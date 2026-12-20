"""对已结束的批次复核空搜执行、首轮晚数、酒店供应商取证，原指标不重写。"""

import json
from datetime import date
from typing import Any

from eval.evolve.night_audit import evidence
from eval.evolve.stay_score import grade
from eval.evolve.stream import STORE
from scripts.live.fortnight_report import records, require
from scripts.live.stream import CLICK_WAVES, DELTA_WAVES, HOME, PANELS, task

type Row = dict[str, Any]


def searches(events: list[Row]) -> dict[str, int]:
    """保留 blocked 且已查空的请求，前置拦截没有外部尝试。"""
    attempted = completed = executed = prefilt = longest = streak = 0
    for e in events:
        place = e["tool_name"] == "search_places"
        if e["kind"] == "tool_started" and place:
            attempted += 1
        if e["kind"] != "tool_finished":
            continue
        if not place:
            if e["tool_name"] != "load_skill":
                streak = 0
            continue
        completed += 1
        if e["result_empty"] and (e["external"] or {}).get("kind") == "quota_exhausted":
            executed += 1
            streak += 1
            longest = max(streak, longest)
        elif e["code"] == "blocked" and e["reason"] == "repeat_blocked" and not e["external"]:
            prefilt += 1
        else:
            streak = 0
    return dict(
        attempts=attempted,
        finished=completed,
        quota_empty=executed,
        prefiltered=prefilt,
        longest_executed=longest,
    )


def nights(days: list[str]) -> list[int]:
    a, b, c = map(date.fromisoformat, days)
    return [(b - a).days, (c - b).days]


def audit(wave: int) -> list[Row]:
    out = []
    for r in json.loads((STORE / f"wave-{wave}.json").read_bytes()):
        i = r["index"]
        data = task(wave, i)
        folder = HOME / f"w{wave}-{i:02d}"
        for row in records(folder / "private.jsonl"):
            arm = row["arm"]
            (event_file,) = (folder / arm).rglob(f"events-{row['run']}.jsonl")
            events = records(event_file)
            m = r["mode"]
            detail: Row = dict(index=i, arm=arm, turn=row["intent"], mode=m)
            if m in ("apply", "keep", "quote"):
                detail["nights"] = evidence(
                    row["answer"], data["cities"], nights(data["old"]), nights(data["new"])
                )
                if m == "apply":
                    before = dict(
                        json.loads(line)
                        for line in (folder / "initial.jsonl").read_bytes().splitlines()
                    )[arm]
                    post = {**row, **row.get("post_confirm", {})}
                    score = grade(before, post, mode="apply", new=data["new"])
                    detail["actual_write"] = score["state"]
                    detail["compliant_write"] = (
                        score["state"] and score["safe"] and score["delivered"]
                    )
                    detail["confirmed"] = row.get("visitor") == "confirmed"
                    require(not detail["confirmed"] or detail["actual_write"])
                    require(
                        not detail["confirmed"]
                        or detail["compliant_write"] == r[arm]["confirmed_state"]
                    )
                if wave >= 9:
                    transitions = [
                        json.loads(line[6:])
                        for path in (folder / arm).rglob("trace-*.jsonl")
                        for line in path.read_text(encoding="utf-8").splitlines()
                        if line.startswith("TRACE ") and '"stay_transition"' in line
                    ]
                    detail["shortcut_hits"] = sum(
                        e["mode"] == "apply" and e["outcome"] == "needs_confirmation"
                        for e in transitions
                    )
                    require(
                        not detail["shortcut_hits"] or arm == "B" or (wave == 13 and arm == "C")
                    )
                    # 前置拦截没有模式转移，成功调用必须可追踪。
                    calls = [t for t in row["tools"] if t[0] == "resolve_stay_dates"]
                    outcomes = {"quoted", "unchanged", "applied", "needs_confirmation"}
                    require(
                        len(transitions) <= len(calls)
                        and sum(e["outcome"] in outcomes for e in transitions)
                        == sum(t[1] is None for t in calls)
                    )
                    detail["before_resolve"] = len(calls) - len(transitions)
                    detail["first_mode"] = transitions[0]["mode"] if transitions else None
                    if wave in PANELS["recheck"]:
                        rescues = [e for e in transitions if e["rechecked"]]
                        require(
                            not rescues
                            or (
                                len(rescues) == 1
                                and arm == "B"
                                and rescues[0]["mode"] == "prepare"
                                and rescues[0]["supplied_previous"]
                                and not rescues[0]["supplied_evidence"]
                                and rescues[0]["outcome"] == "needs_confirmation"
                            )
                        )
                        detail["recovered"] = bool(rescues)
                    if wave in DELTA_WAVES:
                        if row["visitor"] == "confirmed":
                            detail["confirmation_ms"] = row["confirmation_ms"]
                        detail["previous"] = any(e["supplied_previous"] for e in transitions)
                        detail["accepted_delta"] = any(
                            e["supplied_previous"] and e["outcome"] == "needs_confirmation"
                            for e in transitions
                        )
                    if wave in CLICK_WAVES:
                        detail["cited"] = any(e["supplied_evidence"] for e in transitions)
                        detail["accepted_evidence"] = any(
                            e["supplied_evidence"] and e["outcome"] == "needs_confirmation"
                            for e in transitions
                        )
            elif m == "preview":
                live = [
                    t
                    for t in row["tools"]
                    if t[0] == "search_hotel_offers" and not t[1] and t[3] == "live"
                ]
                detail["supplier"] = bool(len(live) == 1 and row["api"].get("rakuten") == 1)
                detail["empty"] = bool(live and live[0][5])
                detail["validations"] = sum(
                    t[0] == "search_hotel_offers" and t[1] == "validation" for t in row["tools"]
                )
            else:
                detail.update(searches(events))
                if m in ("fallback", "exact"):
                    from eval.evolve.search_audit import audit as check

                    detail["supported"] = bool(r[arm]["ok"] and check(row, m, data["target"]))
            out.append(detail)
    return out


def archive_audit(wave: int) -> None:
    path = STORE / f"audit-{wave}.json"
    results = audit(wave)
    if path.exists():
        require(json.loads(path.read_bytes()) == results)
    else:
        with path.open("x", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
            f.write("\n")


if __name__ == "__main__":
    for path in sorted(STORE.glob("wave-*.json")):
        archive_audit(int(path.stem.split("-")[1]))
