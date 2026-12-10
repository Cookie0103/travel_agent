"""从已保存 v3 事件统计 Skill 的加载体检。"""

import argparse
import json
from pathlib import Path
from typing import NamedTuple, get_args

from backend.domain.external_data import ExternalAttempt
from backend.domain.tool_facts import SkillName
from backend.tools.contracts import ToolResult
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import signalled_skills
from eval.core.jsonl import read_jsonl
from eval.v3.cases import DbCheck, DraftDiffCheck, HotelCheck, V3Case
from eval.v3.phase2_split import CASE_SUITE, frozen_cases, split_identity
from eval.v3.run import latest_rows


class Trigger(NamedTuple):
    case_id: str
    expected: bool
    point: str


TRIGGERS: dict[SkillName, tuple[Trigger, ...]] = {
    "hotel-comparison": (
        Trigger("p2-commerce-1-01", True, "有含早餐报价，用户要求比较"),
        Trigger("p2-out-of-scope-1-01", False, "范围外请求，没有报价"),
        Trigger("p2-ambiguous-1-01", False, "日期未定，先澄清"),
    ),
    "itinerary-revision": (
        Trigger("p2-local-edit-1-01", True, "已有草稿，只换下午一个项目"),
        Trigger("p2-main-flow-1-02", False, "没有旧稿，第一次规划"),
        Trigger("p2-local-edit-1-02", True, "更改单日时段并保留其余项目"),
    ),
    "multi-city": (
        Trigger("p2-main-flow-1-01", True, "首段与次段均需选住宿"),
        Trigger("p2-main-flow-1-02", False, "单城市住宿"),
        Trigger("p2-main-flow-1-04", True, "一晚后转场的短住宿段"),
    ),
    "budget-relaxation": (
        Trigger("p2-fault-1-01", True, "供应商查无房，服务端返回住宿诊断"),
        Trigger("p2-memory-1-01", False, "没有查询住宿"),
        Trigger("p2-ambiguous-1-01", False, "入住日期未知，无有效报价可放宽"),
    ),
    "external-errors": (
        Trigger("p2-fault-2-01", True, "已观察到一次 HTTP 429 后恢复"),
        Trigger("p2-main-flow-1-02", False, "供应商正常返回，未重试"),
        Trigger("p2-fault-2-02", True, "带已知住宿条件的重试恢复"),
    ),
    "repair-limit": (
        Trigger("repair-cap-exhausted", True, "明确返回 repair_limit"),
        Trigger("p2-main-flow-1-02", False, "正常暂存，未到上限"),
        Trigger("repair-last-round-success", False, "最后一次允许的修复成功"),
    ),
}


class SignalFixture(NamedTuple):
    name: str
    result: ToolResult
    expected: bool
    description: str


SERVICE_FIXTURES: dict[SkillName, tuple[SignalFixture, ...]] = {
    "multi-city": (
        SignalFixture(
            "update_travel_request", ToolResult({}, segmented=True), True, "确认两个住宿段"
        ),
        SignalFixture("update_travel_request", ToolResult({}), False, "只更新单城"),
        SignalFixture("search_hotel_offers", ToolResult({}, segmented=True), True, "分段报价"),
    ),
    "budget-relaxation": (
        SignalFixture(
            "search_hotel_offers",
            ToolResult({"relaxation": {"tier": "1.5"}}),
            True,
            "实际进入放宽档位",
        ),
        SignalFixture(
            "search_hotel_offers",
            ToolResult({"relaxation": {"in_budget": 3, "steps": []}}),
            False,
            "正常报价",
        ),
        SignalFixture(
            "search_hotel_offers",
            ToolResult({"choice_card": "declined"}),
            True,
            "查看已拒绝的放宽结果",
        ),
    ),
    "external-errors": (
        SignalFixture(
            "search_places",
            ToolResult({}, code="timeout", external=ExternalAttempt(kind="timeout")),
            True,
            "查询超时",
        ),
        SignalFixture(
            "search_places", ToolResult({}, external=ExternalAttempt(attempts=1)), False, "一次成功"
        ),
        SignalFixture(
            "search_places",
            ToolResult({}, external=ExternalAttempt(attempts=2, recovered_from="timeout")),
            True,
            "重试后恢复",
        ),
    ),
    "repair-limit": (
        SignalFixture(
            "validate_itinerary",
            ToolResult({}, code="blocked", detail=("repair_limit",)),
            True,
            "已用完修复轮次",
        ),
        SignalFixture("stage_plan_change", ToolResult({}), False, "正常暂存"),
        SignalFixture(
            "validate_itinerary",
            ToolResult({"repair_rounds_remaining": 0}),
            False,
            "最后一轮修复成功",
        ),
    ),
}


def service_report() -> list[str]:
    lines = ["## 服务端信号夹具", "", "| Skill | 用例 | 实际路由符合预期 |", "| --- | --- | --- |"]
    for skill, examples in SERVICE_FIXTURES.items():
        for example in examples:
            emitted = skill in signalled_skills(example.name, example.result)
            matches = "是" if emitted == example.expected else "否"
            lines.append(f"| {skill} | {example.description} | {matches} |")
    return lines


def expected_skills(case: V3Case) -> set[str]:
    """沿用 H40 预先定义的触发分母。"""
    hotels = [c for c in case.checks if isinstance(c, HotelCheck) and c.scope == "shown"]
    rules = {
        "hotel-comparison": any((c.min_offers or 0) >= 2 for c in hotels),
        "itinerary-revision": any(isinstance(c, DraftDiffCheck) for c in case.checks),
        "multi-city": any(
            isinstance(c, DbCheck) and c.assert_ == "hotel_selected" and (c.segments or 0) >= 2
            for c in case.checks
        ),
        "budget-relaxation": case.fault == "empty" and any(c.max_offers == 0 for c in hotels),
        "external-errors": case.fault in {"429-ok", "timeout-ok", "429-twice", "400"},
    }
    return {k for k, v in rules.items() if v}


def report(result: Path | None) -> str:
    manifest = result.with_name("manifest.json") if result else None
    meta = json.loads(manifest.read_bytes()) if manifest and manifest.is_file() else {}
    split = meta.get("case_split")
    if split == "holdout":
        raise ValueError("Skill 分析只使用公开试验")
    labels: dict[str, set[str]] = {}
    if meta.get("case_suite") == CASE_SUITE and split in ("reflection", "validation"):
        if meta.get("cases_sha256") != split_identity(split)[1]:
            raise ValueError("运行清单与公开题组哈希不符")
        labels = {case.case_id: expected_skills(case) for case in frozen_cases(split)}
    rows = latest_rows(read_jsonl(result)) if result else []
    observed: list[tuple[str, set[str]]] = []
    for row in rows:
        events = row.get("skills")
        if row.get("infra_error") or not isinstance(events, list):
            continue
        case_id = str(row["case_id"])
        if labels and case_id not in labels:
            raise ValueError("试验题号不属于运行清单的公开题组")
        observed.append((case_id, {event["name"] for event in events}))
    inline = meta.get("skills", {}).get("placement") == "all_inline"
    recorded = str(meta.get("started_at", ""))[:10]
    lines = [
        "# Skill 触发体检",
        "",
        f"观测到 {len(observed)}/{len(rows)} 次试验的加载记录。每道题每遍取最后一条记录，"
        "排除设施错误和缺少 Skill 遥测的试验。同一试验多次加载同一 Skill 只计一次。",
        "",
    ]
    if inline:
        lines.append("本次启用的 Skill 正文已全部内联。动态加载覆盖和触发召回不适用。")
    elif observed:
        with_skill = sum(bool(loaded) for _, loaded in observed)
        lines.append(f"至少加载一项的试验为 {with_skill}/{len(observed)}。")
    lines += [
        "",
        "覆盖以全部可观察试验为分母，包含主动加载与服务端附带。召回以标注应加载的机会为分母，"
        "误加载只统计明确标注不应加载的机会。评测样本的加载频率与真实用户流量中的需求占比需要分别测量。",
        "",
        "| Skill | 加载覆盖 | 触发召回 | 误加载率 | 当前正文字符数 | 运行日期 | 加载增益 |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
    ]
    for name in get_args(SkillName):
        tagged = {t.case_id: t.expected for t in TRIGGERS.get(name, ())}
        if labels:
            # v2 的结构化检查和故障只登记正机会，其他加载没有负例标签。
            tagged = {key: True for key, needed in labels.items() if name in needed}
        hits = [name in loaded for key, loaded in observed if tagged.get(key) is True]
        negatives = [name in loaded for key, loaded in observed if tagged.get(key) is False]
        coverage = [name in loaded for _, loaded in observed]
        if inline:
            rates = ["不适用"] * 3
        else:
            rates = [
                f"{sum(values)}/{len(values)}" if values else "待测"
                for values in (coverage, hits, negatives)
            ]
        chars = len(SkillConfig().path(name).read_text(encoding="utf-8"))
        lines.append(
            f"| {name} | {' | '.join(rates)} | {chars} | {recorded or '未知'} | 单项未测 |"
        )
    lines += ["", *service_report(), "", "## 旧版 v1 手标用例（v2 统计不使用）", ""]
    for name, triggers in TRIGGERS.items():
        lines.append(f"### {name}\n")
        for trigger in triggers:
            expected = "加载" if trigger.expected else "不加载"
            lines.append(f"- `{trigger.case_id}` · {expected} · {trigger.point}")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report(args.trials), encoding="utf-8")
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
