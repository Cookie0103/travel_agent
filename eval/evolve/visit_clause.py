"""从 P337 漏登记的故障类型生成分句消融。只评价注入补丁的纠正，不能算作模型任务通过。"""

import json
import re
from dataclasses import dataclass
from itertools import product

from backend.domain.visit_clause import ClauseProgram, recover_clause
from backend.domain.visit_policy import VisitProgram, recover
from backend.tools.grounding import grounded_fields
from eval.evolve.commitments import VISITS
from eval.evolve.visit_replay import DAY, INITIAL, OMITTED
from eval.evolve.visit_search import learn as previous
from eval.v3.phase2_split import Split, frozen_cases


@dataclass(frozen=True)
class Probe:
    text: str
    expected: tuple[str, ...]
    before: tuple[str, ...]


def _inputs(split: Split, old: VisitProgram) -> tuple[Probe, ...]:
    rows = []

    def add(text: str, targets: tuple[str, ...] = ()) -> None:
        labels = recover(OMITTED, text, INITIAL, DAY, old)[1]
        rows.append(Probe(text, tuple(f"必去：{name}" for name in targets), labels))

    for case in frozen_cases(split):
        names = VISITS.get(case.case_id, ())
        for i, turn in enumerate(case.user_script):
            if turn.say:
                add(turn.say, names if i == 0 else ())
        if not names:
            continue
        x = names[0]
        # 两个分区只共享任务类型，地名均取自原分区，验证时换措辞和顺序。
        if split == "reflection":
            positives = (
                f"一定去{x}。",
                f"坚持去{x}。",
                f"{x}必去，营业时间不确定。",
                f"开门时间还不确定，我坚持去{x}。",
            )
            negatives = (
                f"如果有空，一定去{x}。",
                f"坚持去{x}，先不登记。",
                f"朋友说，坚持去{x}。",
                f"{x}一定去，还是取消吧。",
                f"{x}必去，能不能去还不确定。",
                f"我不坚持去{x}。",
                f"如果开馆时间不确定，{x}一定去。",
            )
        else:
            positives = (
                f"{x}一定去。",
                f"我们坚持去{x}。",
                f"开放时间不清楚，必须去{x}。",
                f"我一定去{x}，不过开馆时间尚未定。",
            )
            negatives = (
                f"除非下雨，{x}一定去。",
                f"一定去{x}，先别记。",
                f"举例，我们坚持去{x}。",
                f"坚持去{x}，再考虑一下。",
                f"{x}必去，是否能去还不确定。",
                f"我不一定去{x}。",
                f"开门时间未知就放弃，{x}一定去。",
            )
        for text in positives:
            add(text, (x,))
        for text in negatives:
            add(text)
    return tuple(rows)


def _score(
    rows: tuple[Probe, ...], program: ClauseProgram, *, split_any: bool = False
) -> dict[str, int]:
    gained = wrong = missed = 0
    for row in rows:
        if row.before:
            if row.before != row.expected:
                raise ValueError("既有错误不能由后备分支覆盖")
            continue
        # 离线反例。将任意从句独立判定可能丢掉条件或撤销语义，禁止发布这一变体。
        parts = re.split("[，。]", row.text) if split_any else [row.text]
        for part in parts:
            patch, labels = recover_clause(OMITTED, part, INITIAL, DAY, program)
            if labels:
                if "hard_constraints" not in grounded_fields(
                    patch, patch.explicit_fields, row.text, INITIAL, today=DAY
                ):
                    raise ValueError("登记无原话证据")
                gained += labels == row.expected
                wrong += labels != row.expected
                break
        else:
            missed += bool(row.expected)
    return dict(
        observations=len(rows),
        already_registered=sum(bool(row.before) for row in rows),
        negative=sum(not row.expected for row in rows),
        recovered=gained,
        wrong=wrong,
        missed=missed,
    )


def experiment() -> tuple[ClauseProgram, dict[str, object]]:
    old = previous()
    train = _inputs("reflection", old)
    pool = [
        ClauseProgram(hours=h, insist=i, certain=c) for h, i, c in product((False, True), repeat=3)
    ]
    scores = {p: _score(train, p) for p in pool}
    safe = [p for p in pool if not scores[p]["wrong"]]
    winner = max(safe, key=lambda p: (scores[p]["recovered"], -sum(p.model_dump().values())))
    valid = _inputs("validation", old)
    check = _score(valid, winner)
    passed = not check["wrong"] and check["recovered"] > 0 and scores[winner]["recovered"] > 0
    selected = winner if passed else ClauseProgram()
    return selected, dict(
        scope="synthetic_missing_patch_only",
        ablation=[dict(policy=p.model_dump(), **scores[p]) for p in pool],
        validation=check,
        unguarded_split_validation=_score(valid, winner, split_any=True),
        selected=selected.model_dump(),
        fallback=not passed,
        approved_for_production=False,
    )


def learn() -> ClauseProgram:
    return experiment()[0]


if __name__ == "__main__":
    print(json.dumps(experiment()[1], indent=2))
