"""以 201 题的两个开发分区重放同行字段遗漏。按话轮统计变体支持，单列同源旅程数。"""

import json
import re
from dataclasses import asdict, dataclass
from datetime import date
from itertools import product

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.tools.party_clause import PartyProgram, recover_clause
from backend.tools.party_recovery import Action, recover_party
from eval.evolve.party import Example, examples
from eval.evolve.party import learn as existing
from eval.v3.phase2_split import Split

_DAY = date(2026, 10, 1)
_ACTOR = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"rooms": 1}})
_STATE = TravelRequest()


def _misses(split: Split, actions: tuple[Action, ...]) -> list[Example]:
    """同一句增加独立问句，另作反事实否决。未读 305 题或原始留出。"""
    rows = examples(split)
    if split == "reflection":
        weather, planning = "明天会下雨吗？", "能帮我规划一下行程吗？"
        fact = "同行均为成年人"
    else:
        weather, planning = "那天天气如何？", "可以帮我推荐几家酒店吗？"
        fact = "这次全员成年了"
    expanded = rows.copy()
    for row in rows:
        if row.expected != ():
            continue
        text = re.sub("没(?:有)?(?:小孩|儿童|孩子)", fact, row.text)
        expanded.extend(
            Example(row.family, value, ())
            for value in (row.text + weather, row.text + planning, text, text + weather + planning)
        )
        if split == "reflection":
            # 初版只识别反思集已有的日期、交通词形。补入与城市、时间无关的条件共现。
            expanded.extend(
                Example(row.family, text + extra + weather, ())
                for extra in ("坐公交为主。", "这趟就按慢节奏。")
            )
        expanded.extend(
            Example(row.family, value, None)
            for value in (
                "如果" + text + weather,
                "上次" + text + planning,
                f"广告说“{text}”{weather}",
                text + "还带一名7岁儿童。" + planning,
                text + "但我不确定。" + weather,
                text + "小朋友同行。" + weather,
            )
        )
    return [
        row
        for row in expanded
        if recover_party(_ACTOR, row.text, _STATE, actions, today=_DAY)[1] is None
    ]


@dataclass(frozen=True)
class Score:
    confirmed: int
    missed: int
    wrong: int
    unchanged_negatives: int
    sources: int


def _score(rows: list[Example], program: PartyProgram, *, discard_context: bool = False) -> Score:
    success = wrong = missed = 0
    sources = set()
    for row in rows:
        clauses = re.split("[，。；？！]", row.text) if discard_context else [row.text]
        for text in clauses:
            result, fired = recover_clause(_ACTOR, text, _STATE, _DAY, program)
            if not fired:
                continue
            if (
                result.set_fields.child_ages != ()
                or result.explicit_fields != _ACTOR.explicit_fields
            ):
                raise ValueError("不合规的同行修复")
            if row.expected == ():
                success += 1
                sources.add(row.family)
            else:
                wrong += 1
            break
        else:
            missed += row.expected == ()
    return Score(success, missed, wrong, len(rows) - success - missed - wrong, len(sources))


def experiment() -> tuple[PartyProgram, dict[str, object]]:
    actions = existing()
    train = _misses("reflection", actions)
    pool = [
        PartyProgram(weather=w, planning=p, collective=c, details=d)
        for w, p, c, d in product((False, True), repeat=4)
    ]
    scores = {p: _score(train, p) for p in pool}
    eligible = [p for p, s in scores.items() if not s.wrong and s.sources >= 2]
    winner = max(
        eligible,
        default=PartyProgram(),
        key=lambda p: (scores[p].confirmed, -sum(p.model_dump().values())),
    )
    validation = _misses("validation", actions)
    result = _score(validation, winner)
    passed = result.sources >= 2 and not result.wrong
    selected = winner if passed else PartyProgram()
    return selected, dict(
        scope="synthetic_party_omission_after_existing_recovery",
        ablation=[dict(program=p.model_dump(), **asdict(s)) for p, s in scores.items()],
        initial_rejected=asdict(_score(validation, winner.model_copy(update={"details": False}))),
        validation_reused_for_context_diagnosis=True,
        validation=asdict(result),
        unguarded_split=asdict(_score(validation, winner, discard_context=True)),
        selected=selected.model_dump(),
        fallback=not passed,
        approved_for_production=False,
    )


def learn() -> PartyProgram:
    return experiment()[0]


if __name__ == "__main__":
    print(json.dumps(experiment()[1], indent=2))
