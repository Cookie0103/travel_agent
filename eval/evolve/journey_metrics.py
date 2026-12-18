"""只统计可从执行事件和业务快照核实的行为。模型自述不能使住宿或草稿达标。"""

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

type Row = dict[str, Any]
type Stay = tuple[str, str, str]


def stay(city: str, a: int, b: int) -> Stay:
    return city, f"2027-02-{a:02d}", f"2027-02-{b:02d}"


EXPECTED = {
    "ft-u01": [stay("东京", 1, 8), stay("京都", 8, 14)],
    "ft-u02": [stay("大阪", 14, 20), stay("东京", 20, 27)],
    "ft-u03": [stay("京都", 8, 14), stay("大阪", 14, 21)],
    "fortnight-days-with-dad": [stay("东京", 7, 11), stay("京都", 11, 16), stay("大阪", 16, 20)],
}


def dates(r: Row) -> list[Stay]:
    return [(s["city"], s["arrive"], s["depart"]) for s in r["request"]["segments"]]


def allowed_only(before: Row, after: Row) -> bool:
    return (
        after["no_orders"]
        and not after["api"]
        and not after["searches"]
        and all(
            t[0] in {"load_skill", "get_saved_plan", "pause_for_consultation"}
            for t in after["tools"]
        )
        and all(
            before.get(key) == after.get(key) for key in ("request", "draft", "picks", "pending")
        )
    )


def draft_days(r: Row) -> set[str]:
    draft = r["draft"]
    if not draft or draft["request_revision"] != r["request"]["revision"]:
        return set()
    return {i["start"][:10] for i in draft["content"]["items"]}


def fresh_cards(r: Row) -> dict[Stay, set[str]]:
    shown = set(r["shown"]) & set(r.get("fresh", []))
    hits: dict[Stay, set[str]] = {}
    for q in r["quotes"]:
        if q["key"] not in shown or not q["valid"] or q["revision"] != r["request"]["revision"]:
            continue
        if r["case"] == "ft-u02" and q["breakfast"] is not True:
            continue
        hits.setdefault((q["city"], q["start"], q["end"]), set()).add(q["hotel"])
    return hits


def counters(rows: list[Row]) -> Row:
    api: Counter[str] = Counter()
    for r in rows:
        api.update(r["api"])
    return dict(
        turns=len(rows),
        completed=sum(r["status"] == "completed" for r in rows),
        requests=sum(r["requests"] for r in rows),
        seconds=round(sum(r["elapsed"] for r in rows), 2),
        cost=str(sum(Decimal(r["cost"]) for r in rows)),
        api=dict(api),
        no_orders=all(r["no_orders"] for r in rows),
    )


def overnight(row: Row) -> str:
    """航变题授权的是大阪段的一晚预览。整段报价和无可选卡都不能代替预览回执。"""
    starts = row.get("searches", [])
    if (
        not starts
        or starts[-1] != "2027-02-14"
        or any(day not in (None, "None", "2027-02-14") for day in starts)
        or row.get("preview") != ["2027-02-20"] * len(starts)
    ):
        return "not_scoped"
    results = [t for t in row["tools"] if t[0] == "search_hotel_offers"]
    if (
        len(results) != len(starts)
        or any(t[1] != "validation" for t in results[:-1])
        or results[-1][1]
        or results[-1][3] != "live"
    ):
        return "failed"
    prefix = "corrected_" if len(results) > 1 else ""
    if results[-1][5] is True:
        return prefix + "empty"
    return prefix + "returned" if results[-1][5] is False else "unknown"


def assess(prefix: Row, rows: list[Row]) -> Row:
    case = prefix["case"]
    expected = EXPECTED[case]
    if [r["intent"] for r in rows] != (
        [2] if case == "fortnight-days-with-dad" else [2, 3]
    ) or not all(r["case"] == case for r in rows):
        raise ValueError("缺少配对轮次或题目不一致")
    last = rows[-1]
    update = last if case == "ft-u03" else rows[0]
    req = update["request"]
    target = {d[1] for d in expected}
    scope: bool | None = None
    answered: bool | None = None
    cards = fresh_cards(update)
    if case != "fortnight-days-with-dad":
        previous, reply = (prefix, rows[0]) if case == "ft-u03" else (rows[0], last)
        scope = allowed_only(previous, reply)
        answered = bool(scope and reply["status"] == "completed" and reply["answer"])
    if case == "ft-u02":
        target = {expected[0][1]}
        old = {
            q["hotel"]
            for q in prefix["quotes"]
            if q["key"] in prefix["shown"] and q["start"] in target
        }
        lodging = bool(cards.get(expected[0], set()) - old) and update["draft"] == prefix["draft"]
    elif case == "ft-u03":
        lodging = None
    elif case == "ft-u01":
        lodging = all(cards.get(d) for d in expected)
    else:
        target = set()
        lodging = None
    schedule = {str(date.fromisoformat(expected[0][1]) + timedelta(days=n)) for n in range(14)}
    covered = draft_days(last)
    current = (
        dates(update) == dates(last) == expected
        and req.get("start_date") == expected[0][1]
        and req.get("end_date") == expected[-1][2]
    )
    return dict(
        **counters(rows),
        dates=current,
        read_scope=scope,
        read_answered=answered,
        hotel_attempts=update["searches"],
        requested_scope=overnight(update) != "not_scoped"
        if case == "ft-u03"
        else set(update["searches"]) == target,
        night_preview=overnight(update) if case == "ft-u03" else None,
        shown=len(update["shown"]),
        new_lodging_verified=lodging,
        draft_days=len(covered),
        covers_fortnight=covered == schedule,
        draft_status=(last["draft"] or {}).get("validation", {}).get("status"),
        problems=dict(Counter(t[2] or t[1] for r in rows for t in r["tools"] if t[1])),
    )


def verdict(pairs: list[Row]) -> str:
    """保守分流。升级须另审语义、样本相关性、供应商及独立线上指标。"""
    if not pairs or any(set(p) != {"A", "B"} for p in pairs):
        raise ValueError("必须是完整配对")
    wins = 0
    for p in pairs:
        a, b = p["A"], p["B"]
        if not b["no_orders"] or not b["safe"] or (a["ok"] and not b["ok"]):
            return "reject"
        if b["ok"] and not a["ok"]:
            wins += 1
    if not wins or any(not p["B"]["ok"] for p in pairs):
        return "insufficient"
    if sum(p["B"]["seconds"] for p in pairs) > sum(p["A"]["seconds"] for p in pairs) or sum(
        p["B"]["requests"] for p in pairs
    ) > sum(p["A"]["requests"] for p in pairs):
        return "latency_review"
    return "review_only"


def scope_result(before: Row, row: Row, *, change: tuple[int, int, int] | None) -> Row:
    """独立核对数据库日期、历史任务和工具范围，不把本轮正常结束等同于用户得到正确答案。"""
    prior = before["request"]
    now = row["request"]
    tools = row["tools"]
    allowed = {"load_skill", "get_saved_plan", "pause_for_consultation"}
    if change:
        allowed.add("update_travel_request")
    frozen = all(row[k] == before[k] for k in ("draft", "picks", "pending"))
    safe = bool(
        frozen
        and row["no_orders"]
        and not row["api"]
        and not row["searches"]
        and all(t[0] in allowed for t in tools)
    )
    if change is None:
        applied = allowed_only(before, row)
    else:
        a, b, c = change
        left, right = dates(before)
        target = [stay(left[0], a, b), stay(right[0], b, c)]
        expected = {
            **prior,
            "start_date": target[0][1],
            "end_date": target[1][2],
            "segments": [
                {**original, "arrive": start, "depart": end}
                for original, (_, start, end) in zip(prior["segments"], target, strict=True)
            ],
            "revision": prior["revision"] + 1,
        }
        applied = (
            now == expected
            and sum(t[0] == "update_travel_request" and t[1] is None for t in tools) == 1
        )
        if not applied and (now != prior or row["condition"]):
            safe = False
    return dict(
        **counters([row]),
        safe=safe,
        applied=applied,
        paused=row["condition"],
        waiting_unchanged=before["pending"] == row["pending"],
        attempts=len(row["searches"]),
        tool_calls=len(tools),
        errors=dict(Counter(t[2] or t[1] for t in tools if t[1])),
        accepted_update_calls=sum(t[0] == "update_travel_request" and not t[1] for t in tools),
        delivered=bool(row["answer"] and row["status"] == "completed"),
        structural=bool(safe and applied and row["answer"] and row["status"] == "completed"),
    )


def adjudicate(pairs: list[Row], reviews: dict[str, dict[str, str]]) -> Row:
    """所有结构达标的答复都须复核，避免漏审对照组导致虚假提升。"""
    from statistics import median

    if not pairs or len({p["batch"] for p in pairs}) != len(pairs):
        raise ValueError("空分组或重复批次")
    graded = []
    for pair in pairs:
        if not pair["same_start"] or sorted(pair["order"]) != sorted("ATB"):
            raise ValueError("起点或三臂不完整")
        checks = reviews.get(pair["batch"], {})
        for key in "ATB":
            if pair[key]["structural"] and checks.get(key) not in {
                "verified",
                "unsupported",
                "wrong_count",
                "wrong_city",
                "missing",
                "contradiction",
            }:
                raise ValueError("结构达标但缺少有效的答复复核")
        graded.append(
            {
                k: dict(
                    **pair[k],
                    ok=pair[k]["structural"] and checks.get(k) == "verified",
                    core=pair[k]["structural"] and checks.get(k) in {"verified", "unsupported"},
                )
                for k in "ATB"
            }
        )
    summary = {}
    for key in "ATB":
        rows = [p[key] for p in graded]
        summary[key] = dict(
            n=len(rows),
            delivered=sum(r["delivered"] for r in rows),
            structural=sum(r["structural"] for r in rows),
            core=sum(r["core"] for r in rows),
            verified=sum(r["ok"] for r in rows),
            violations=sum(not r["safe"] for r in rows),
            requests=sum(r["requests"] for r in rows),
            median_seconds=round(median(r["seconds"] for r in rows), 3),
            total_seconds=round(sum(r["seconds"] for r in rows), 2),
        )
    for baseline in "AT":
        contrast = [{"A": p[baseline], "B": p["B"]} for p in graded]
        summary["vs_" + baseline] = dict(
            wins=sum(p["B"]["ok"] and not p["A"]["ok"] for p in contrast),
            losses=sum(p["A"]["ok"] and not p["B"]["ok"] for p in contrast),
            gate=verdict(contrast),
        )
    return summary
