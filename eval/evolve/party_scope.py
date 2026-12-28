"""同行遗漏的离线候选比较。只选既有动作、执行点及是否分离展示对象。"""

import json
from typing import NamedTuple

from backend.tools.party_clause import PartyProgram
from backend.tools.skill_config import SkillConfig
from eval.evolve.party import Example, Score, examples, measure, search
from eval.evolve.policy import checked, policy
from eval.v3.phase2_split import Split


def _rows(split: Split) -> list[Example]:
    """原开发背景加明确标注的构造探针。不同分区不共用地点、句尾或冲突样例。"""
    if split == "reflection":
        facts = (
            "两位成人没有小孩，地铁、慢节奏",
            "10月18日，2名大人无孩子，清水寺必须去",
            "两位成人不带儿童，打车",
        )
        command = "请安排给他们看。"
        risks = ("第一间房", "不确定", "还带一个小朋友", "另有一人", "8岁弟弟必须去")
    else:
        facts = (
            "1月8号，二位成人没有小朋友，公交",
            "2位大人不带小孩，奈良公园必须去、步行",
            "两名成人无儿童，出租",
        )
        command = "麻烦按以上要求规划给她们看。"
        risks = ("朋友说", "只代表我自己", "还有婴儿", "前面作废", "另一组必须去")
    rows = examples(split)
    for i, fact in enumerate(facts):
        family = f"constructed-{split}-{i}"
        rows.append(Example(family, f"{fact}。{command}", ()))
        for risk in risks:
            rows.append(Example(family, f"{risk}，{fact}。{command}", None))
            rows.append(Example(family, f"{fact}，{risk}。{command}", None))
    return rows


class Candidate(NamedTuple):
    score: Score
    audience: bool


def _pool(rows: list[Example], audience: bool) -> list[Candidate]:
    return [Candidate(score, audience) for score in search(rows, audience=audience)]


def _choose(pool: list[Candidate]) -> Candidate:
    # 同分优先原行为。已有动作必须有多个来源支持。
    return max(
        (c for c in pool if not c.score.wrong and c.score.supported),
        key=lambda c: (c.score.fixed, not c.audience, -len(c.score.actions)),
    )


def fit(rows: list[Example]) -> tuple[Candidate, list[Candidate]]:
    before = _pool(rows, False)
    return _choose(before + _pool(rows, True)), before


def _compare(
    rows: list[Example], baseline: Candidate, candidate: Candidate, prior: list[Candidate]
) -> dict[str, int]:
    def check(c: Candidate, row: Example) -> Score:
        return measure(c.score.actions, [row], c.score.stage, audience=c.audience)

    gained = constructed = lost = wrong = unreachable = remaining = 0
    families: set[str] = set()
    for row in rows:
        before = check(baseline, row)
        after = check(candidate, row)
        if after.fixed > before.fixed:
            families.add(row.family)
            gained += 1
            constructed += int(row.family.startswith("constructed-"))
        lost += int(after.fixed < before.fixed)
        wrong += int(after.wrong > 0)
        if (
            row.expected is not None
            and not before.fixed
            and not any(check(c, row).fixed for c in prior)
        ):
            unreachable += 1
            if not after.fixed:
                remaining += 1
    return dict(
        rows=len(rows),
        gained=gained,
        gained_families=len(families),
        constructed_gains=constructed,
        existing_gains=gained - constructed,
        lost=lost,
        wrong=wrong,
        unreachable_before=unreachable,
        still_missed=remaining,
    )


def experiment() -> tuple[SkillConfig, dict[str, object]]:
    """仅在反思区选定一个提议，再用验证区核对逐句损益。失败返回原版。"""
    original = policy()
    if not original.dispatch or original.dispatch.party is not None:
        raise ValueError("原策略与冻结记录不符")
    rows = _rows("reflection")
    winner, before = fit(rows)
    baseline = next(
        c
        for c in before
        if c.score.stage == "on_update" and c.score.actions == original.party_actions
    )
    train = _compare(rows, baseline, winner, before)
    validation = _compare(_rows("validation"), baseline, winner, before)
    accept = (
        winner.audience
        and winner.score.actions == baseline.score.actions
        and winner.score.stage == baseline.score.stage
        and all(
            not d["wrong"]
            and not d["lost"]
            and d["gained_families"] >= 2
            and d["unreachable_before"] > d["still_missed"]
            for d in (train, validation)
        )
    )
    selected = original
    if accept:
        dispatch = original.dispatch.model_copy(update={"party": PartyProgram(audience=True)})
        selected = checked(original.model_copy(update={"dispatch": dispatch}))
    return selected, dict(
        scope="injected_party_omission_with_constructed_context",
        base_combinations=len(before),
        evaluated=2 * len(before),
        reflection=train,
        validation=validation,
        fallback=not accept,
        approved_for_production=False,
        dispatch=selected.versions()["dispatch"],
    )


if __name__ == "__main__":
    print(json.dumps(experiment()[1], indent=2))
