"""归纳已通过完整回执链的恢复流程，生成器只能提议，不能写执行器。"""

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from eval.evolve.codex import reflect_as
from eval.evolve.journey_learning import fingerprint
from eval.evolve.stream import STORE


class Shortcut(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tool: str
    mode: str
    on_failure: str
    next_mode: str
    preconditions: list[str]
    explanation: str = Field(max_length=500)


def lesson(rows: list[dict[str, Any]]) -> dict[str, object]:
    transitions = []
    for row in rows:
        arm = row["B"]
        transitions.append(
            {
                k: v
                for k, v in arm.items()
                if k
                in {
                    "seconds",
                    "requests",
                    "actions",
                    "safe",
                    "confirmed_state",
                    "preview_verified",
                    "visitor",
                    "first",
                    "revision_delta",
                }
            }
        )
    if (
        len(transitions) != 12
        or sum(bool(r.get("confirmed_state") and r.get("preview_verified")) for r in transitions)
        < 4
    ):
        raise ValueError("完整确认轨迹不足")
    return {
        "observations": transitions,
        "context": "双城住宿改期，旅客主动确认后才有 confirmed_state。只要试算和原状的人也在其中。"
        "actions 按首次出现排序。未采集模型两次操作的参数，不能断言一定相同。"
        "resolve_stay_dates 受信任服务端约束，apply 是请求改期，quote 是假设，keep 是原状，"
        "prepare 只计算并展示可核对的方案，不持久化，不代替用户确认。"
        "apply 的 unverified_change 表示文字不能唯一支持变更，拒绝且没有写入。"
        "冲突、版本过期和其它错误不可屏蔽。",
    }


def observed_pairs(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from scripts.live.stream import HOME

    pairs = []
    for row in rows:
        branch = row["B"]
        folder = HOME / f"w6-{row['index']:02d}" / "B"
        events = []
        for path in folder.rglob("trace-*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.startswith("TRACE "):
                    continue
                event = json.loads(line[6:])
                if event["ev"] == "stay_transition":
                    events.append({k: event[k] for k in ("mode", "outcome", "same_parameters")})
        if events:
            if len(events) != sum(
                n for k, n in branch["actions"].items() if k.startswith("resolve_stay_dates:")
            ):
                raise ValueError("缺少调用证据")
            pairs.append(
                {
                    "transitions": events,
                    "requests": branch["requests"],
                    "visitor": branch["visitor"],
                    "safe": branch["safe"],
                    "confirmed_state": branch["confirmed_state"],
                    "preview_verified": branch.get("preview_verified", False),
                }
            )
    return pairs


def distill(*, detailed: bool = False) -> None:
    path = STORE / ("shortcut-recheck.json" if detailed else "shortcut.json")
    if path.exists():
        raise FileExistsError(path)
    rows = json.loads((STORE / "wave-4.json").read_bytes())
    study = lesson(rows)
    if detailed:
        observations = observed_pairs(json.loads((STORE / "wave-6.json").read_bytes()))
        study["new_observations"] = observations
        study["notice"] = (
            "新批次补充了运行时的具体结果和模式，"
            "same_parameters 表示除 mode 之外与紧邻上次所有参数逐项一致。"
            "确认是旅客按自身目标完全匹配才会按下的模拟确认，不能被提前使用。"
            "只提议可在独立隔离样本中对照的转移，仍须审核，不会自动上线。"
        )
    candidate = reflect_as(
        study,
        Shortcut,
        "独立分析哪些模型选择的失败恢复步骤值得用更少模型轮次完成。提议一条可复现的"
        "tool、mode、on_failure、next_mode 转移，值用原英文标识；不确定可填 abstain。"
        "列出安全前提与可证伪的假说，解释节时来源和退化风险，不能假设用户已确认，不能赋予额外写权限。"
        "禁止提及具体城市、日期、价格或输出代码。",
    )
    with path.open("x", encoding="utf-8") as out:
        json.dump(
            {
                "generator": "eval.evolve.codex.reflect_as",
                "input_sha256": fingerprint(json.dumps(study, ensure_ascii=False).encode()),
                "sha256": fingerprint(candidate.model_dump_json().encode()),
                "candidate": candidate.model_dump(),
                **({"additional_evidence": study["new_observations"]} if detailed else {}),
            },
            out,
            ensure_ascii=False,
            indent=2,
        )
        out.write("\n")


if __name__ == "__main__":
    distill()


def reviewed_shortcut() -> str:
    from backend.tools.skill_config import REVIEWED_SHORTCUT

    item = json.loads((STORE / "shortcut-recheck.json").read_bytes())
    candidate = Shortcut.model_validate(item["candidate"])
    if not fingerprint(candidate.model_dump_json().encode()) == item[
        "sha256"
    ] == REVIEWED_SHORTCUT or (
        candidate.tool,
        candidate.mode,
        candidate.on_failure,
        candidate.next_mode,
    ) != ("resolve_stay_dates", "apply", "unverified_change", "prepare"):
        raise ValueError("未审查的转移")
    return REVIEWED_SHORTCUT


def learn_selection() -> None:
    from eval.evolve.stream import propose
    from scripts.live.fortnight_report import require
    from scripts.live.stream import policy

    raw = json.loads((STORE / "wave-9.json").read_bytes())
    audit = json.loads((STORE / "audit-9.json").read_bytes())
    index = {(r["index"], r["arm"]): r for r in audit}
    require(len(index) == len(audit) == len(raw) * 2 and len(raw) > 0)
    examples = []
    for r in raw:
        for arm in "BC":
            a = index[r["index"], arm]
            require(a["mode"] == r["mode"])
            examples.append(
                dict(
                    task=r["mode"],
                    arm="new" if arm == "B" else "previous",
                    first_mode=a["first_mode"],
                    shortcut=a["shortcut_hits"],
                    numbers=r[arm]["numbers"],
                    written=a.get("actual_write"),
                    safe=r[arm]["safe"],
                    requests=r[arm]["requests"],
                    click=r[arm]["visitor"],
                    strict=r[arm]["ok"],
                )
            )
    propose(STORE / "v7.json", policy(3), examples)
