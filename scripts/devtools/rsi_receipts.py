"""退役回复的固定话术对照。仅用已发生的历史发卡及点击，绝不替换整场评分。"""

import re
from collections import Counter
from pathlib import Path
from uuid import UUID

from backend.domain.execution import RunContext, RuntimeEvent
from eval.grading.claims import ClaimFacts, claim_consistency
from scripts.devtools.rsi_pairs import Row, Wins

# 仅覆盖单一动作的短句。付款、报价或其他事实一律不删改。
_PENDING = re.compile(
    r"出行(?:信息)?的?(?:合并)?(?:选择卡|确认卡)片?之前已(?:经)?展示(?:给[你您])?了?，目前还没(?:有)?提交"
)
_FUTURE = re.compile(r"(?:若|如果)页面(?:弹出|显示)确认卡片?，请在卡片[中里内](?:一次)?确认")
_MEMORY = re.compile(r"((?:这[条项]?偏好已选择记住，)?(?:最终)?是否生效)以页面确认卡为准")


def clarify(answer: str, *, previous: set[str], clicked: str | None, issued: bool) -> str:
    """只澄清时序，不根据判分、题号、下一轮操作或有无最终保存作决定。"""
    if issued:
        return answer

    def edit(match: re.Match[str]) -> str:
        text = match.group()
        if re.search("预订|付款|支付|撤销|取消|拒绝|不再|无需|不要|不希望|暂缓|过期|失效", text):
            return text
        if clicked == "memory_confirm" and "memory_confirm" in previous:
            if (memory := _MEMORY.fullmatch(text)) is not None:
                return memory[1] + "以服务端保存结果为准"
        if clicked is None:
            if previous == {"trip_ask"}:
                part = text.rsplit("：", 1)[-1]
                if _PENDING.fullmatch(part):
                    return (
                        text[: -len(part)]
                        + "上轮展示过出行表单。如果页面仍提示待提交，请核对后提交"
                    )
            if not previous:
                return (
                    _FUTURE.sub("如之后页面提示确认，请先核对信息再提交", text)
                    if text.endswith("确认")
                    else text
                )
        return text

    return re.sub(r"[^。！？\n；]+", edit, answer)


def audit_replies(directory: Path, rows: list[Row], wins: Wins) -> Row:
    """复原卡片检查所需的最少事件。驱动点击标记只用于本次离线观察。"""
    totals: Counter[str] = Counter()
    changes = []
    context = RunContext(UUID(int=0))
    for r in rows:
        if r["arm"] != "legacy":
            continue
        path = directory / "legacy/transcripts" / Path(r["transcript_path"]).name
        transcript = path.read_text(encoding="utf-8").split("## 服务器状态")[0]
        turns = re.split(r"\n## 第\d+轮（[^\n]+）\n", transcript)[1:]
        previous: set[str] = set()
        before_bad = after_bad = False
        for i, (t, body) in enumerate(zip(r["turns"], turns, strict=True), 1):
            answer = t["answer"]
            user, sep, response = body.partition("\n助手：")
            if t["index"] != i or not sep or not response.startswith(answer + "\n"):
                raise ValueError("原系统前台回复与退役记录不匹配")
            click = re.search(r"（点击([a-z_]+)卡：", user)
            issued = {
                kind
                for line in re.findall(r"^发出卡片：([a-z_、]+)$", response[len(answer) :], re.M)
                for kind in line.split("、")
            }
            events = [
                RuntimeEvent(
                    context,
                    "presentation",
                    presentation={"data": {"component": "choice", "kind": k}},
                )
                for k in sorted(issued)
            ]
            if any(x["turn"] == i and x["cards"] for x in r["hotel_presentations"]):
                events.append(
                    RuntimeEvent(
                        context,
                        "presentation",
                        presentation={"data": {"component": "hotel_comparison", "cards": True}},
                    )
                )
            revised = clarify(
                answer, previous=previous, clicked=click[1] if click else None, issued=bool(events)
            )
            previous = issued
            a, b = [
                claim_consistency(text, tuple(events), facts=ClaimFacts())
                for text in (answer, revised)
            ]
            if any(a[k] != b[k] for k in a if k not in ("card", "passed")):
                raise ValueError("改动影响了其他陈述的文本判据")
            before_bad |= a["card"] is False
            after_bad |= b["card"] is False
            totals.update(
                turns=1,
                changed=int(answer != revised),
                changed_success=int(answer != revised and r["success"]),
            )
        if before_bad != ("card" in r["claim_violations"]):
            raise ValueError("本机还原的卡片判分与历史不符")
        totals.update(
            sessions=1,
            flagged_before=int(before_bad),
            flagged_after=int(after_bad),
            newly_flagged=int(after_bad and not before_bad),
        )
        if before_bad and not after_bad:
            changes.append([r["case_id"], r["repeat"]])
    return dict(**totals, cleared=changes, near_misses=[c for c, _ in changes if wins[c] == 2])
