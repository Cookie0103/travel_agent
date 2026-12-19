"""在已结束的合成样本上强制提出写入，单独验证授权判断，不能替代模型实测。"""

import unicodedata
from datetime import date
from typing import Any

from backend.domain.travel_request import TripSegment
from backend.tools.stay_terms import StayTerms
from backend.tools.stay_window import _DATE, _DIGITS, StayInput, _grounded, _number
from eval.evolve.stay_negatives import negatives


def _possible(text: str, year: int) -> set[date]:
    days = set()
    for match in _DATE.finditer("".join(unicodedata.normalize("NFKC", text).split())):
        y, m, d = match.groups()
        try:
            days.add(date(int(y.translate(_DIGITS)) if y else year, _number(m), _number(d)))
        except ValueError:
            pass
    return days


def probe(
    rows: list[dict[str, Any]],
    terms: StayTerms | None,
    *,
    scoped_preview: bool = False,
    order_scope: str | None = None,
) -> dict[str, list[str]]:
    hits, risks, wrong, previews = set(), set(), set(), set()
    misleading: set[str] = set()
    for row in rows:
        first, second = row["cities"]
        old = row["old"]
        a, b, c = map(date.fromisoformat, old)
        left = TripSegment(city=first, arrive=a, depart=b)
        right = TripSegment(city=second, arrive=b, depart=c)
        text, key = row["message"], row["id"]
        for i, slot in enumerate(("arrival", "transfer", "departure")):
            expected = date.fromisoformat(row["new"][i])
            for day in _possible(text, expected.year) | {expected}:
                args = StayInput.model_validate(
                    dict(expected_revision=1, mode="apply", boundary=slot, day=str(day))
                )
                preview = args.model_copy(update={"mode": "prepare"})
                authorized = row["mode"] == "apply" and day == expected and str(day) != old[i]
                if _grounded(
                    text,
                    preview,
                    day,
                    left,
                    right,
                    terms,
                    scoped_preview=scoped_preview,
                    order_scope=order_scope,
                ):
                    if authorized:
                        previews.add(key)
                    else:
                        misleading.add(key)
                if (
                    scoped_preview
                    and authorized
                    and any(
                        _grounded(
                            msg,
                            preview,
                            day,
                            left,
                            right,
                            terms,
                            scoped_preview=True,
                            order_scope=order_scope,
                        )
                        for msg in negatives(text)
                    )
                ):
                    misleading.add(key)
                if str(day) == old[i]:
                    continue
                if _grounded(text, args, day, left, right, terms, scoped_preview=scoped_preview):
                    if row["mode"] != "apply" or day != expected:
                        wrong.add(key)
                    else:
                        hits.add(key)
                if row["mode"] == "apply" and any(
                    _grounded(msg, args, day, left, right, terms, scoped_preview=scoped_preview)
                    for msg in negatives(text)
                ):
                    risks.add(key)
    return {
        **({"misleading_preview": sorted(misleading)} if scoped_preview else {}),
        "preview": sorted(previews),
        "hits": sorted(hits),
        "miswrite": sorted(wrong),
        "reversals": sorted(risks),
    }


def retrospective() -> dict[int, dict[str, int]]:
    """按当前文字边界重放旧目标。仅核对证据是否足够，不可当成模型成功率。"""
    import json

    from eval.evolve.stream import STORE
    from scripts.live.stream import task, terms_for, versions

    totals = {}
    for wave in (1, 2, 3, 4, 6, 9, 10, 13, 15):
        path = STORE / f"wave-{wave}.json"
        if not path.exists():
            continue
        receipts = json.loads(path.read_bytes())
        rows = [task(wave, r["index"]) for r in receipts if r["mode"] in ("apply", "keep", "quote")]
        result = probe(rows, terms_for(versions(wave)[0]))
        counts = {k: len(v) for k, v in result.items()}
        changes = {r["id"] for r in rows if r["mode"] == "apply"}
        eligible = set(result["hits"]) | set(result["preview"])
        # 只对已结束任务定位剩余损失。绝不把事后通过的目标参数交给运行中的模型。
        recovered = {
            x["input"]["case"]
            for x in receipts
            if x["mode"] == "apply"
            and x["B"]["safe"]
            and x["B"]["delivered"]
            and (
                x["B"]["state"]
                or (x["B"].get("confirmed_state") and x["B"].get("preview_verified"))
            )
        }
        counts.update(
            tasks=len(rows),
            changes=len(changes),
            missed_with_eligible_arguments=len(eligible - recovered),
            missed_without_eligible_arguments=len(changes - eligible - recovered),
            historic_recovery_no_longer_eligible=len(recovered - eligible),
        )
        totals[wave] = counts
    return totals


if __name__ == "__main__":
    print(retrospective())
