"""逐题对照关闭、强规则和搜索结果，单列与真实交付之间的证据缺口。"""

from eval.evolve import repair_policy, repair_replay
from eval.v3.phase2_split import Split, frozen_cases
from scripts.devtools.rsi_pairs import Row


def check_split(split: Split, data: Row) -> None:
    """对照冻结来源及任务标注。禁止按触发次数重复计分或漏掉失败题。"""
    sources = {case.case_id: case.seed_id or "" for case in frozen_cases(split)}
    rows = repair_replay.dataset(split)
    targets = {r.task for r in rows if r.expected != repair_replay.Facts()}
    if (
        not targets
        or not all(sources.values())
        or sources != data["source_by_task"]
        or len(sources) != data["tasks"]
        or len(rows) != data["turns"]
        or len(set(sources.values())) != data["sources"]
        or len(targets) != data["targets"]
        or sorted(targets) != data["target_ids"]
        or len({sources[t] for t in targets}) != data["target_sources"]
        or data["arms"].keys() != {"off", "fixed", "learned"}
    ):
        raise ValueError("修复对照的任务、来源或标注不完整")
    for name, arm in data["arms"].items():
        results = arm["outcomes"]
        wrong = set(arm["wrong_ids"])
        if (
            results.keys() != targets
            or any(type(v) is not bool for v in results.values())
            or sum(results.values()) != arm["passed"]
            or len(targets) - sum(results.values()) != arm["missed"]
            or not wrong <= sources.keys()
            or sorted(wrong) != arm["wrong_ids"]
            or len(wrong) != arm["wrong"]
            or len(wrong - targets) != arm["background_errors"]
            or any(results[t] for t in wrong & targets)
            or not 0 <= arm["changed_turns"] <= len(rows)
            or (name == "off" and (wrong or arm["passed"] or arm["changed_turns"]))
        ):
            raise ValueError("逐题得分、背景错误或关闭对照不符")
    fixed, learned = (data["arms"][k]["outcomes"] for k in ("fixed", "learned"))
    ceiling = data["ceiling"]
    unreachable = set(ceiling["unreachable"])
    extra = {t for t in targets - unreachable if not fixed[t]}
    if (
        not unreachable <= targets
        or any(fixed[t] or learned[t] for t in unreachable)
        or sorted(extra) != ceiling["extra_tasks"]
        or sorted({sources[t] for t in extra}) != ceiling["extra_sources"]
    ):
        raise ValueError("学习结果与可用动作的覆盖上限矛盾")
    for a, b, key in ((fixed, learned, "gained_sources"), (learned, fixed, "lost_sources")):
        if sorted({sources[t] for t in targets if not a[t] and b[t]}) != data[key]:
            raise ValueError("增益或退化来源不符")


def inspect_repair(baseline: Row, *, verify_local: bool) -> Row:
    data: Row = repair_policy.report()
    if data["scope"] != "injected_request_repair":
        raise ValueError("修复对照试验范围错误")
    search = data["search"]
    if (
        not 0 < search["distinct"] == len(search["attempts"]) <= search["proposals"]
        or search["fallback"] is not (search["selected"] == search["fixed"])
        or not search["fallback"]
        and not any(
            step["eligible"] and step["policy"] == search["selected"] for step in search["attempts"]
        )
    ):
        raise ValueError("反思选择与原始搜索记录不匹配")
    # 旧记录没有决策前补丁内容。其他条件即使全过，也不能自动开始真实调用。
    blocks = ["missing_pre_action_state"]
    if not verify_local:
        blocks.append("local_receipts_not_verified")
    for split in ("reflection", "validation"):
        part = data[split]
        check_split(split, part)
        if len(part["ceiling"]["extra_sources"]) < 2:
            blocks.append(f"{split}_insufficient_action_space")
        if len(part["gained_sources"]) < 2:
            blocks.append(f"{split}_insufficient_increment_over_fixed")
        if part["lost_sources"] or part["arms"]["learned"]["wrong"]:
            blocks.append(f"{split}_regression_or_wrong_write")
        if data["search"]["fallback"] and part["arms"]["fixed"] != part["arms"]["learned"]:
            raise ValueError("回退后的结果与强规则不一致")
    if set(data["reflection"]["source_by_task"].values()).intersection(
        data["validation"]["source_by_task"].values()
    ):
        raise ValueError("反思与验证来源交叉")
    real = baseline["retired"]
    cap = real["candidate"]
    if cap["sessions"] < real["required"][0] or len(cap["new_hits"]) < real["required"][1]:
        blocks.append("insufficient_legacy_opportunities")
    return dict(benchmark=baseline, injected=data, blocks=blocks, decision="stop")
