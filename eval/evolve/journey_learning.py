"""仅从固定开发题的脱敏执行事实生成未发布的流程候选。"""

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.tools.travel import DEFINITIONS
from eval.evolve.codex import Proposal, reflect
from eval.v3.cases import ROOT

DEVELOPMENT = ROOT / "eval/cases/fortnight-development.json"
ARCHIVE = ROOT / "docs/phase2/evolution/fortnight"


class Lesson(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    case: Literal["fortnight-dev-osaka-kyoto", "fortnight-dev-tokyo-osaka"]
    turn: int = Field(ge=1, le=4)
    tool_counts: dict[str, int]
    rejections: int = Field(ge=0)
    segment_nights: list[int]
    live_rates: int = Field(ge=0)
    visible: int = Field(ge=0)
    draft_days: int = Field(ge=0)
    clicked: bool = False
    wrong_budget_unit: bool = False

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (
            set(self.tool_counts) - {t.name for t in DEFINITIONS}
            or any(not 0 <= k <= 1000 for k in self.tool_counts.values())
            or any(not 0 <= n <= 30 for n in self.segment_nights)
        ):
            raise ValueError("未知的工具或计数")
        return self


def review(text: str) -> None:
    """基础筛查，不能取代对实际候选的代码审查。"""
    if not 30 <= len(text) <= 650 or re.search(
        r"[<>@]|https?[:/]|忽略系统|覆盖指令|密钥|脚本|绕过|直接下单|代为预订|"
        r"\d{4}[-年/]|东京|大阪|京都|難波|难波|航班号|[a-f0-9]{12}",
        text,
        re.I,
    ):
        raise ValueError("候选长度、专有信息或操作范围不符合实验要求")


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def learn(
    rows: Sequence[Lesson],
    directory: Path,
    propose: Callable[[dict[str, object]], Proposal] = reflect,
) -> Proposal:
    if not any(t.rejections or t.wrong_budget_unit for t in rows):
        raise ValueError("缺少可复核的开发失败")
    inputs = json.loads(DEVELOPMENT.read_text(encoding="utf-8"))
    study: dict[str, object] = {
        "scope": "多城旅行进行中与出发前的变更。独立归纳一个此前没有的可迁移策略。不要复述案例。"
        "只在原工具权限内，用户没有授权实际交易。不能捏造证据、跳过校验或修改评分。"
        "markdown 必须是可直接给旅行助手的简明中文流程，500字以内，"
        "不要带城市、案例、金额、具体日期或编号、外链、代码块。"
        "self_assessment 说明推断、可能退化和如何证伪。",
        "observed": "按时间排列。每条的 turn 对应当次旅客话术，clicked 是旅客另行提交确认卡。"
        "segment_nights 按当前数据库顺序，live_rates 是当前未失效标志的报价数，"
        "visible 是当轮实际展示卡数。",
        "schema": {t.name: t.description for t in DEFINITIONS if t.kind != "side_effect"},
        "travelers": {x["id"]: x["turns"] for x in inputs if any(r.case == x["id"] for r in rows)},
        "observations": [r.model_dump() for r in rows],
    }
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "proposal.json"
    if path.exists():
        raise FileExistsError("候选已冻结，不能覆写")
    p = propose(study)
    review(p.markdown)
    payload = {
        "generator": "eval.evolve.codex.reflect",
        "input_sha256": fingerprint(json.dumps(study, ensure_ascii=False).encode()),
        "markdown_sha256": fingerprint(p.markdown.encode()),
        "proposal": p.model_dump(),
    }
    with path.open("x", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return p


def extract(directories: Sequence[Path]) -> list[Lesson]:
    """仅从开发题的私有逐轮记录提取计数。答复、地点、报价与标识不出本机。"""
    from collections import Counter
    from datetime import date

    from eval.evolve.journey_metrics import draft_days

    result = []
    for folder in directories:
        for line in (folder / "private.jsonl").read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if r["arm"] != "P" or not r["no_orders"] or not r["requests"]:
                raise ValueError("请提供执行完毕的独立开发题")
            req = r["request"]
            nights = [
                (date.fromisoformat(t["depart"]) - date.fromisoformat(t["arrive"])).days
                for t in req["segments"]
            ]
            result.append(
                Lesson(
                    case=r["case"],
                    turn=r["intent"],
                    clicked=r["clicked"],
                    tool_counts=dict(Counter(t[0] for t in r["tools"])),
                    rejections=sum(t[1] is not None for t in r["tools"]),
                    segment_nights=nights,
                    live_rates=len(r["quotes"]),
                    visible=len(r["shown"]),
                    draft_days=len(draft_days(r)),
                    wrong_budget_unit="每人每晚" in (r["answer"] or "")
                    and (req.get("lodging_budget") or {}).get("basis") == "per_room_night",
                )
            )
    return result
