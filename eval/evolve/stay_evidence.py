"""从退役的动作轨迹和强制正确参数对照生成一次只读候选，不读新题。"""

import json
from collections import Counter
from typing import Any

from eval.evolve.codex import reflect
from eval.evolve.journey_learning import fingerprint, review
from eval.evolve.stay_replay import probe
from eval.evolve.stream import STORE
from eval.evolve.stream_metrics import check_wave
from scripts.live.stream import order_scope, policy, task, terms_for, versions


def observations(wave: int) -> dict[str, Any]:
    if wave not in (15, 28):
        raise ValueError("只能读取退役批次")
    rows = json.loads((STORE / f"wave-{wave}.json").read_bytes())
    check_wave(wave, rows)
    events = json.loads((STORE / f"audit-{wave}.json").read_bytes())
    stats: Counter[str] = Counter()
    for e in events:
        a = rows[e["index"]][e["arm"]]
        stats[
            " / ".join(
                [
                    e["mode"],
                    "tools" if e["arm"] == "T" else "skill",
                    str(e["first_mode"]),
                    ",".join(a["actions"]),
                    str(a["confirmed_state"]),
                    str(a["numbers"]),
                ]
            )
        ] += 1
    forced = probe(
        [task(wave, i) for i in range(len(rows))],
        terms_for(versions(wave)[0]),
        scoped_preview=wave == 28,
        order_scope=order_scope(bind=True, command=True) if wave == 28 else None,
    )
    return dict(
        actions=dict(stats),
        perfect_arguments_preview=len(forced["preview"]),
        perfect_arguments_write=len(forced["hits"]),
    )


def study() -> dict[str, object]:
    return {
        "任务": (
            "主动诊断上一版在新分布为何失效，提出一个可泛化的新工具使用策略。输出 ski"
            "ll=modification，markdown供旅行助手直接使用，中文不超"
            "过480字，不含案例、地点、人名、数字日期、编号和代码块。self_asse"
            "ssment写出可检验假设和失败风险。"
        ),
        "目标": (
            "两城单处改期只需用户点击确认。不得代用户提交或要求手填。区分实际修改、假设、"
            "保持和撤回，尽量一次调用内完成，答准住宿晚数，不操作订单。"
        ),
        "统计": (
            "键是用户意图/是否加载策略/工具首步/工具结局/是否合规确认成功/正文晚数是"
            "否完整，值为次数。每批18个需要改期。perfect_arguments为强"
            "制喂入正确日期和边界后的工具验证机会，无法直接作为模型成功率。"
        ),
        "早期": observations(15),
        "上一版": policy(8),
        "近期": observations(28),
        "诊断": (
            "旧校验在解析多日期、简写日号和非行程对象的否定时存在误拒绝。拒绝不能证明日期本身选错。"
        ),
        "工具契约": (
            "resolve_stay_dates 用当前 expected_revisi"
            "on，boundary=arrival 首站入住/transfer 换城/d"
            "eparture 末站离开，day 为目标 ISO 日期。mode=keep"
            " 时 boundary=none 且省略 day。quote 只试算，app"
            "ly 请求直接写入（严格限制），prepare 只读展示确认卡，校验后前端负"
            "责，未经点击未保存。prepare 与 quote 新增可选 evidenc"
            "e 为当前用户消息中连续逐字原文，复杂或多日期需要定位变更对象与目标日的原句"
            "，不能拼写解释或摘背景。服务端核对原文和日期，全文撤回仍阻止出卡。返回逐城及"
            "合计晚数。不修改工具、评分和预算。"
        ),
    }


def counterfactual() -> dict[str, object]:
    """反思输入只复算初筛，后加的动作核对另验。强制正确参数及撤回反例。"""
    from datetime import date

    from backend.domain.travel_request import TripSegment
    from backend.tools.stay_delta import DeltaInput, eligible_delta
    from backend.tools.stay_window import _evidence_matches
    from eval.evolve.stay_negatives import negatives

    counts: Counter[str] = Counter()
    for w in (15, 23, 24, 26, 28):
        for i in range(24):
            r = task(w, i)
            if r["mode"] != "apply":
                continue
            (j,) = (j for j in range(3) if r["old"][j] != r["new"][j])
            a, b, c = map(date.fromisoformat, r["old"])
            left = TripSegment(city=r["cities"][0], arrive=a, depart=b)
            right = TripSegment(city=r["cities"][1], arrive=b, depart=c)
            args = DeltaInput.model_validate(
                dict(
                    expected_revision=1,
                    mode="prepare",
                    day=r["new"][j],
                    previous_day=r["old"][j],
                    boundary=("arrival", "transfer", "departure")[j],
                    evidence=r["message"],
                )
            )
            day = date.fromisoformat(r["new"][j])
            for label, inputs in (
                ("请求", [r["message"]]),
                ("撤回或仅咨询反例", negatives(r["message"])),
            ):
                for text in inputs:
                    quoted = _evidence_matches(text, args, day, left, right)
                    delta = eligible_delta(
                        text, args.model_copy(update={"evidence": None}), left, right
                    )
                    counts[f"{label}/引文预览={quoted}/差异预览={delta}"] += 1
    return dict(counts)


def next_study() -> dict[str, object]:
    from eval.evolve.stay_repeat import read

    rows, details = read(29)
    by_arm = {}
    for arm in ("T", "A", "C", "B"):
        outcomes: Counter[str] = Counter()
        for r in rows:
            a = r[arm]
            d = details[r["index"], arm]
            outcomes[
                "/".join(
                    map(
                        str,
                        (
                            r["mode"],
                            d["first_mode"],
                            d["cited"],
                            a["visitor"],
                            a["confirmed_state"],
                            a["numbers"],
                            a["seconds"] <= 15,
                        ),
                    )
                )
            ] += 1
        by_arm[arm] = dict(outcomes)
    return {
        "任务": "分析失败的机制。自己决定可迁移的下一版行动策略。仅用现有工具，"
        "不能修改权限、跳过确认、要求用户手填或编造参数。中文 markdown 最多480字，"
        "不写样本、人名、地名、具体日期、金额或编号。skill=modification。自评风险和证伪方式。",
        "目标": "用户实际要改日期时，一轮得到准确方案，点击确认即可完成。区分只读和撤回，"
        "报告两城各自及总晚数。避免不必要的等待。",
        "上版": policy(11),
        "对照": "已结束的四臂实测。A旧工具旧指引，T更新工具无指引，C更新工具旧指引，"
        "B更新工具上版。首步/引文是否提供/是否点击/合规办成/正文晚数完整/15秒内。"
        "每臂18个改期和5个只读，一条额外只读题中断未纳入。",
        "观察": by_arm,
        "新工具可行性诊断": counterfactual(),
        "局限": "离线可行性仅代表给定正确日期和边界时是否可能出卡，不代表模型会成功。引文使用整句。"
        "反例在同句上追加撤回或只读语境。反例彼此相关。",
        "契约": "resolve_stay_dates 仅调整双城中的一处，expected_revision 必须取当前请求。"
        "boundary=arrival 首城入住、transfer 换城、departure 末城退房，day 是目标 ISO 日期。"
        "prepare 给出只读确认卡，用户自行点击一次由服务端保存，模型无提交权，"
        "quote 只试算，keep 配合 none 并省略日期保持原状。prepare/quote 支持"
        "逐字 evidence 引文路径，也支持 previous_day 路径。previous_day 是当前数据库中该边界"
        "原有的 ISO 日期，校验差异和全文中的新日期，不需要引文，不执行写入。"
        "拒绝、版本冲突、日期不清楚时不能冒充完成，不能操作真实订单。",
    }


def generate(*, delta: bool = False) -> None:
    data = next_study() if delta else study()
    candidate = reflect(data)
    review(candidate.markdown)
    record = dict(
        generator="eval.evolve.codex.reflect",
        study=data,
        parent_sha256=fingerprint(policy(11 if delta else 8).encode()),
        markdown_sha256=fingerprint(candidate.markdown.encode()),
        proposal=candidate.model_dump(),
    )
    with (STORE / ("v12.json" if delta else "v11.json")).open("x", encoding="utf-8") as dest:
        json.dump(record, dest, ensure_ascii=False, indent=2)
        dest.write("\n")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--delta", action="store_true")
    generate(delta=parser.parse_args().delta)
