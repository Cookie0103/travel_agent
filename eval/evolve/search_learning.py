"""从已退役的检索与跨段故障里提议独立的流程修订，不读取新旅客。"""

import json

from eval.evolve.stream import STORE, propose
from scripts.live.fortnight_report import require
from scripts.live.stream import policy


def learn_search() -> None:
    rows = []
    for wave in (1, 2, 3):
        batch = json.loads((STORE / f"wave-{wave}.json").read_bytes())
        for row in batch:
            if row["mode"] not in ("fallback", "exact"):
                continue
            rows.append(
                {
                    "task": row["mode"],
                    "tools": row["B"]["actions"],
                    "empty": row["B"]["empty"],
                    "grounded": row["B"]["numbers"],
                    "delivered": row["B"]["delivered"],
                    "passed": row["B"]["ok"],
                    "control_passed": row["T"]["ok"],
                }
            )
    require(len(rows) == 6 and not all(x["passed"] for x in rows))
    (flight,) = json.loads((STORE / "wave-5.json").read_bytes())
    require(flight["mode"] == "return" and flight["billing"]["no_orders"])
    rows.append(
        dict(
            task="multiple_boundary_changes_and_hotel_preview_and_planning",
            diagnosis=flight["diagnosis"]["followup"],
            returned_early=True,
        )
    )
    propose(STORE / "v4.json", policy(3), rows)


if __name__ == "__main__":
    learn_search()


def learn_retry() -> None:
    """只给生成器已结束的取证数量、任务类型与成败，不传原始检索词和原文。"""
    from scripts.live.fortnight_report import records
    from scripts.live.stream import HOME

    batch = json.loads((STORE / "wave-7.json").read_bytes())
    require(len(batch) == 12)
    rows = []
    for r in batch:
        pair = records(HOME / f"w7-{r['index']:02d}" / "private.jsonl")
        for record in pair:
            a = record["arm"]
            require(record["case"] == r["input"]["case"] and record["requests"] == r[a]["requests"])
            observed = record["search_evidence"]
            rows.append(
                dict(
                    task=r["mode"],
                    policy="current" if a == "B" else "prior",
                    tools_order=[e["name"] for e in observed],
                    evidence_counts=[len(e["titles"]) for e in observed],
                    offered_alternative=any(
                        t in record["answer"] for e in observed for t in e["titles"]
                    ),
                    passed=r[a]["ok"],
                    requests=r[a]["requests"],
                )
            )
    (flight,) = json.loads((STORE / "wave-8.json").read_bytes())
    rows.append(
        dict(
            task="multi_boundary_replan",
            partial_draft=True,
            returned_early=True,
            dates_changed=flight["diagnosis"]["followup"]["dates"],
            night_preview=flight["diagnosis"]["followup"]["night_preview"],
            requested_days=14,
            after_user_chose_skip=flight["continuation"]["draft_days"],
            routes_used=flight["continuation"]["api"].get("routes", 0),
        )
    )
    propose(STORE / "v5.json", policy(4), rows)


def learn_coverage() -> None:
    propose(STORE / "v6.json", policy(5), coverage(8))


def coverage(wave: int) -> list[dict[str, object]]:
    from collections import Counter

    from eval.evolve.journey_metrics import draft_days
    from scripts.live.fortnight_report import records
    from scripts.live.stream import HOME

    require(wave in (8, 12, 14))
    (flight,) = json.loads((STORE / f"wave-{wave}.json").read_bytes())
    rows = records(HOME / f"w{wave}-00" / "private.jsonl")
    require(len(rows) == 3 and rows[-1]["clicked"] and flight["billing"]["no_orders"])
    data = []
    for i, r in enumerate(rows):
        data.append(
            dict(
                coverage_diagnosis=True,
                turn=i + 1,
                tools=[t[0] for t in r["tools"]],
                result_sizes=[t[4] for t in r["tools"]],
                errors=[t[1] for t in r["tools"]],
                api=r["api"],
                requested_days=14,
                requested_cities=2,
                actual_days=len(draft_days(r)),
                user_skip=r["clicked"],
                dates_correct=flight["diagnosis"]["followup"]["dates"] if i > 0 else False,
                status=r["draft"]["validation"]["status"] if r["draft"] else None,
                checks=dict(Counter(c["status"] for c in r["draft"]["validation"]["checks"]))
                if r["draft"]
                else {},
                requests=r["requests"],
            )
        )
    return data


def learn_long() -> None:
    observations = [
        dict(row, repeat_after_improving_catalog=w == 14) for w in (12, 14) for row in coverage(w)
    ]
    path = STORE / "v9.json"
    if path.exists():
        raise FileExistsError(path)
    propose(path, policy(6), observations)
