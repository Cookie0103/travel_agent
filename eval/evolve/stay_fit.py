"""从退役失败拟合最小复核动作集合。模型生成指引，离线搜索只选择经过审查的动作。"""

import itertools
import json
from collections import Counter
from datetime import date, timedelta
from typing import Any

from backend.domain.travel_request import MAX_NIGHTS, TripSegment
from backend.tools.stay_delta import DeltaInput, matches_delta
from backend.tools.stay_recheck import ACTIONS, Action, reconsider
from eval.evolve.codex import reflect
from eval.evolve.journey_learning import fingerprint, review
from eval.evolve.stay_negatives import negatives
from eval.evolve.stream import STORE
from eval.evolve.stream_metrics import check_wave
from scripts.live.fortnight_report import require
from scripts.live.stream import policy, task

RETIRED = (15, 23, 24, 26, 28, 29, 33)
type Row = dict[str, Any]
type Choice = tuple[Action, ...]
type Example = tuple[str, DeltaInput, TripSegment, TripSegment]


def fit(gains: dict[Choice, set[tuple[int, str]]]) -> Choice:
    # 每个选中动作都必须额外解释至少两个来源不同的训练组。按覆盖优先，再选更小的集合。
    choices = [
        acts
        for acts, ids in gains.items()
        if all(
            len({g for g, _ in ids - gains[tuple(a for a in acts if a != removed)]}) >= 2
            for removed in acts
        )
    ]
    return min(choices, key=lambda a: (-len(gains[a]), len(a), a))


def example(data: Row, slot: int, day: date) -> Example:
    a, b, c = map(date.fromisoformat, data["old"])
    left = TripSegment(city=data["cities"][0], arrive=a, depart=b)
    right = TripSegment(city=data["cities"][1], arrive=b, depart=c)
    args = DeltaInput.model_validate(
        dict(
            expected_revision=1,
            mode="prepare",
            boundary=("arrival", "transfer", "departure")[slot],
            previous_day=data["old"][slot],
            day=str(day),
        )
    )
    return data["message"], args, left, right


def audit(actions: Choice, samples: list[Row]) -> dict[str, int]:
    # 包括所有读请求及不合意目标。保守检查所有复核放行，包括旧路径也能放行的。
    counts: Counter[str] = Counter()
    for item in samples:
        old = list(map(date.fromisoformat, item["old"]))
        if item["mode"] == "apply":
            (slot,) = (i for i in range(3) if item["new"][i] != item["old"][i])
            text, args, left, right = example(item, slot, date.fromisoformat(item["new"][slot]))
            for veto in negatives(text):
                counts["vetoes"] += 1
                counts["veto_errors"] += int(reconsider(veto, args, left, right, actions))
        for offset in range((old[2] - old[0]).days - MAX_NIGHTS, MAX_NIGHTS + 1):
            for j in range(3):
                day = old[0] + timedelta(days=offset)
                days = old.copy()
                days[j] = day
                if not days[0] < days[1] < days[2] or day == old[j]:
                    continue
                if item["mode"] == "apply" and str(day) == item["new"][j]:
                    continue
                counts["incorrect"] += 1
                counts["accepted_incorrect"] += int(reconsider(*example(item, j, day), actions))
    return dict(counts)


def study() -> Row:
    combinations = [t for n in range(len(ACTIONS) + 1) for t in itertools.combinations(ACTIONS, n)]
    gains: dict[Choice, set[tuple[int, str]]] = {acts: set() for acts in combinations}
    failed = eligible = 0
    samples = []
    behavior: Counter[str] = Counter()
    for w in RETIRED:
        rows = json.loads((STORE / f"wave-{w}.json").read_bytes())
        check_wave(w, rows)
        for row in rows:
            data = task(w, row["index"])
            samples.append(data)
            if data["mode"] != "apply":
                continue
            arm = row["B"]
            if w == 33:
                behavior[
                    repr(
                        (
                            arm["actions"],
                            arm["confirmed_state"],
                            arm["numbers"],
                            arm["seconds"] <= 15,
                        )
                    )
                ] += 1
            if arm["confirmed_state"] or not arm["actions"].get("resolve_stay_dates:blocked"):
                continue
            failed += 1
            (j,) = (i for i in range(3) if data["new"][i] != data["old"][i])
            trial = example(data, j, date.fromisoformat(data["new"][j]))
            if matches_delta(*trial):
                continue
            eligible += 1
            for choice in combinations:
                if reconsider(*trial, choice):
                    gains[choice].add((10 * w + row["index"] // 8, row["input"]["case_sha"]))
    chosen = fit(gains)
    safety = audit(chosen, samples)
    require(not safety["veto_errors"] and not safety["accepted_incorrect"])
    return dict(
        retired=list(RETIRED),
        attempts=len(samples),
        blocked=failed,
        missed_even_with_correct_parameters=eligible,
        alternatives=len(gains),
        review_all=len(gains[ACTIONS]),
        selected=list(chosen),
        recoverable=len(gains[chosen]),
        single_action={k: len(gains[(k,)]) for k in ACTIONS},
        ablation={k: len(gains[tuple(a for a in chosen if a != k)]) for k in chosen},
        safety=safety,
        observations=dict(behavior),
    )


def request(stats: Row) -> Row:
    return {
        "上版": policy(12),
        "契约精度": "请保留实际工具及字段英文名，让执行模型知道当前原值的参数名。"
        "核算只指计算晚数。返回已经自动生成卡片，不可调用额外工具展示。",
        "学习": stats,
        "目标": (
            "诊断失败，写一版可用于新旅客的中文 modification "
            "Skill。只输出动作原则，不列例题、编号、代码、城市、人名、"
            "具体日期、金额或阈值。markdown 最多 380 字。"
            "自主选择一轮服务的策略，不在用户交互中反思。自评风险和证伪方法。"
        ),
        "观察说明": (
            "observations 为上一组实测中的工具及结果、"
            "是否确认后合规完成、正文是否报齐各城与总晚数、是否在15秒内。"
            "其他为历史失败的理想参数重放，不能视为真实成功。"
            "多余动作即使被拦截也算失败。"
        ),
        "契约": (
            "resolve_stay_dates 为唯一需要的业务工具，"
            "结果自动显示，不需额外展示工具。用当前 "
            "expected_revision、唯一 boundary "
            "(arrival 首城入住、transfer 换城、"
            "departure 最后离开)，day 为目标 ISO 日期。"
            "改期仅用 prepare，等待用户确认，严禁代填代确认、写入、"
            "动订单。仅算用 quote；保持用 keep 配合 none "
            "省略日期。previous_day 为对应边界在当前计划里的 "
            "ISO 原值，不是事件日期。evidence 可选连续逐字原文。"
            "仅提供 previous_day "
            "而不带引文时支持服务端同参只读复核，拒绝后不要重试。"
        ),
    }


def generate() -> None:
    stats = study()
    payload = request(stats)
    candidate = reflect(payload)
    review(candidate.markdown)
    result = dict(
        generator="eval.evolve.codex.reflect",
        study=payload,
        parent_sha256=fingerprint(policy(12).encode()),
        markdown_sha256=fingerprint(candidate.markdown.encode()),
        proposal=candidate.model_dump(),
    )
    with (STORE / "v14.json").open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")


if __name__ == "__main__":
    generate()
