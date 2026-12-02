"""在第二阶段已登记的公开展示上，配对复算两种顺序。不会遍历其他运行。"""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean
from typing import Any

from backend.domain.hotel_ranking import display_order, explicit_priority, station_walk_minutes
from backend.tools.grounding import money_amounts
from eval.commerce.parameters import Registry, load_parameters
from eval.commerce.score import score
from eval.commerce.trials import _basket, _lodging_budget, market
from eval.v3.phase2_split import frozen_cases, split_identity

PUBLIC_RUNS = (
    "20261128T023011Z-2ffe72",
    "20261128T024210Z-3badfb",
    "20261128T025408Z-60c9db",
    "20261129T035538Z-e372ce",
    "20261129T073730Z-da7be7",
    "20261129T085520Z-2b083f",
    "20261129T103439Z-8e3977",
    "20261129T115259Z-4f9b08",
    "20261129T132038Z-5173c9",
    "20261130T103626Z-49f07e",
    "20261130T111223Z-9ce6dc",
)
HEADER = re.compile(r"^## 第(\d+)轮（用户([^，]+)，[^）]+）\n用户：(.*?)\n助手：", re.M | re.S)
type Pair = tuple[float, float, float, float]


def budget_at_display(
    setup: dict[str, Any] | None,
    final: dict[str, Any],
    messages: list[str],
    stay: dict[str, Any],
    scored_upper: float | None,
) -> tuple[float | None, str]:
    # setup 是开场条件。后续只从截至展示时的用户原话应用明确的每晚上限。
    budget = None if setup is None else setup.get("lodging_budget")
    source = "initial" if setup is not None else "legacy_terminal_proxy"
    if setup is None:
        budget = final.get("lodging_budget")
    for message in messages:
        if "点击budget_relaxation卡：accept" in message and scored_upper is not None:
            # 拿同一段、同一展示轮已登记的计价上限，只在确实按过接受卡时采用。
            budget = {
                "amount": {"upper": scored_upper},
                "basis": "per_room_night",
                "currency": "JPY",
            }
            source = "accepted_card"
        for clause in re.split(r"[，,。；;]", message):
            if re.search(r"每(?:间每)?晚|每房晚|一晚.*(?:不超过|以内)", clause):
                amounts = money_amounts(clause)
                if len(amounts) == 1:
                    nightly_limit = float(next(iter(amounts)))
                    budget = {
                        "amount": {"upper": nightly_limit},
                        "basis": "per_room_night",
                        "currency": "JPY",
                    }
                    source = "user"
    if budget is None:
        return None, source
    return _lodging_budget({**stay, "lodging_budget": budget}), source


def measure(
    cards: list[dict[str, Any]],
    stay: dict[str, Any],
    upper: float | None,
    family: bool,
    registry: Registry,
) -> tuple[float, float]:
    result = score(
        _basket(cards, stay, market()), upper or 15_000, "family" if family else "general", registry
    )
    return result.booking_probability, result.total_jpy


def summary(pairs: list[Pair]) -> dict[str, Any]:
    if not pairs:
        return {"groups": 0, "gate": None}
    old_p, new_p, old_s, new_s = (mean(values) for values in zip(*pairs, strict=True))
    dp = mean(new - old for old, new, _, _ in pairs)
    ds = mean(new - old for _, _, old, new in pairs)
    return {
        "groups": len(pairs),
        "old_probability": old_p,
        "new_probability": new_p,
        "paired_probability": dp,
        "old_score": old_s,
        "new_score": new_s,
        "paired_score": ds,
        "gate": dp >= 0 and ds >= 0,
    }


def replay(root: Path) -> dict[str, Any]:
    registry = load_parameters()
    cases = {c.case_id: c for part in ("reflection", "validation") for c in frozen_cases(part)}
    legacy = (
        split_identity("reflection", archived_v1=True)[0]
        | split_identity("validation", archived_v1=True)[0]
    )
    pairs: list[Pair] = []
    direct: list[Pair] = []
    counts: Counter[str] = Counter()
    by_run: dict[str, Any] = {}
    seen: set[str] = set()
    unpriced = []
    for run_id in PUBLIC_RUNS:
        directory = root / run_id
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        allowed = legacy if run_id in PUBLIC_RUNS[:3] else cases.keys()
        if not set(manifest["cases"]) <= allowed:
            raise ValueError("运行含未登记的公开题号")
        run_pairs: list[Pair] = []
        registered = set(manifest["cases"])
        observed: set[str] = set()
        for line in (directory / "trials.jsonl").read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            case_id, trace = row["case_id"], row["trace_id"]
            if case_id not in registered or case_id in observed or trace in seen:
                raise ValueError("重复试验或公开题号不符")
            observed.add(case_id)
            seen.add(trace)
            counts["trial"] += 1
            if not row["hotel_presentations"]:
                continue
            counts["trial_shown"] += 1
            transcript = (directory / row["transcript_path"]).resolve()
            if transcript.parent != (directory / "transcripts").resolve():
                raise ValueError("公开运行对话路径超出目录")
            dialogue, sep, tail = transcript.read_text(encoding="utf-8").rpartition(
                "\n## 服务器状态\n"
            )
            if not sep:
                raise ValueError("公开运行缺终态")
            final = json.loads(tail)["request"]
            messages = {int(n): (user, text) for n, user, text in HEADER.findall(dialogue)}
            for presentation in row["hotel_presentations"]:
                counts["presentation"] += 1
                turn = presentation["turn"]
                user = messages[turn][0]
                current = [
                    text for n, (actor, text) in messages.items() if n <= turn and actor == user
                ]
                setup: dict[str, Any] | None = None
                if case_id in cases or user != "A":
                    initial = cases[case_id].setup if case_id in cases and user == "A" else None
                    setup = initial.request.model_dump(mode="json") if initial else {}
                priorities = explicit_priority(
                    [
                        *reversed(current),
                        *((setup or {}).get("hard_constraints") or []),
                        *((setup or {}).get("soft_constraints") or []),
                    ]
                )
                groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for card in presentation["cards"]:
                    groups[json.dumps(card["stay"], sort_keys=True)].append(card)
                for original in groups.values():
                    counts["group"] += 1
                    counts["cards"] += len(original)
                    stay = original[0]["stay"]
                    scored_upper = next(
                        (
                            group["budget_jpy"]
                            for group in (row.get("commerce") or {}).get("groups", [])
                            if group["turn"] == turn and group["stay"] == stay
                        ),
                        None,
                    )
                    upper, source = budget_at_display(setup, final, current, stay, scored_upper)
                    if any(card.get("total") is None for card in original):
                        unpriced.append((run_id, case_id, turn))
                        continue
                    cards = [
                        {**card, "station_walk_minutes": station_walk_minutes(card)}
                        for card in original
                    ]
                    family = bool(stay.get("child_ages"))
                    ordered = display_order(cards, upper, priorities, family=family)

                    p0, s0 = measure(cards, stay, upper, family, registry)
                    p1, s1 = measure(ordered, stay, upper, family, registry)
                    pair = (p0, p1, s0, s1)
                    run_pairs.append(pair)
                    if source != "legacy_terminal_proxy":
                        direct.append(pair)
                    counts[source] += 1
        if observed != registered:
            raise ValueError("公开运行缺少登记的试验")
        pairs.extend(run_pairs)
        by_run[run_id] = summary(run_pairs)
    return {
        "counts": dict(counts),
        "all": summary(pairs),
        "contemporaneous": summary(direct),
        "by_run": by_run,
        "unpriced": unpriced,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = replay(args.results_root)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["all"], ensure_ascii=False))
    return 0 if report["all"]["gate"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
