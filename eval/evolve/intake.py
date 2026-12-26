"""对反思区原话注入不同字段遗漏，按旅程选择能稳定修复的执行方案。"""

from dataclasses import dataclass
from datetime import date
from itertools import product

from pydantic import TypeAdapter

from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)
from backend.tools.intake import Intake, recover
from eval.v3.phase2_split import frozen_cases

# 下标是用户脚本位置。每条只给出人工复核的事实；房间已知可来自初始状态。
_LABELS = (
    ("rf-mem-01-b", 3, "奈良", 11, 21, 23, ()),
    ("rf-mem-03-a", 3, "京都", 12, 14, 16, ()),
    ("rf-mid-01-c", 0, "福冈", 12, 6, 8, (6,)),
)
_TODAY = date(2026, 10, 24)


@dataclass(frozen=True)
class Replay:
    program: Intake
    stable: int
    fixed: int
    wrong: int
    changed: int
    controls: int


def search() -> list[Replay]:
    cases = {c.case_id: c for c in frozen_cases("reflection")}
    rows = []
    for whole, child, stay, rooms in product((False, True), repeat=4):
        p = Intake(whole=whole, child=child, stay=stay, rooms=rooms)
        stable = fixed = wrong = changed = controls = 0
        for cid, index, city, month, start, end, ages in _LABELS:
            source = cases[cid].user_script[index].say
            assert source
            # 两条原话的“两天”与含首尾的三日区间冲突，原话必须拒绝。
            # 仅为遗漏注入重放构造一个移除时长的对照输入，不改题库或实际模型试次。
            text = source.replace("两天", "").replace("两日游", "")
            target = dict(
                city=city,
                adults=2 if ages else 1,
                rooms=1,
                child_ages=ages,
                start_date=date(_TODAY.year, month, start),
                end_date=date(_TODAY.year, month, end),
            )
            before = TravelRequest(rooms=1, adults=2) if "间房" not in text else TravelRequest()
            # 同一个约束在三种遗漏下均能恢复，才给整条轨迹记稳定修复。
            restored = 0
            for drop in (
                {"child_ages"},
                {"start_date", "end_date"},
                {"rooms", "child_ages", "end_date"},
            ):
                fields = {k: v for k, v in target.items() if k not in drop}
                patch = ConversationRequestPatch.model_validate(
                    {"expected_revision": 0, "set": fields}
                )
                trial, added = recover(patch, text, before, _TODAY, p)
                result, _ = apply_request_patch(before, trial, _TODAY)
                restored += all(getattr(result, k) == v for k, v in target.items())
                wrong += any(getattr(result, k) != target[k] for k in added)
                changed += bool(added)
                if source != text:
                    controls += 1
                    wrong += bool(recover(patch, source, before, _TODAY, p)[1])
                for extra in (
                    "如果",
                    "他说",
                    "上次",
                    "别改，",
                    "第二组，",
                    "另一间房，",
                    "12月2日或",
                ):
                    controls += 1
                    wrong += bool(recover(patch, extra + text, before, _TODAY, p)[1])
            valid = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": target})
            controls += 1
            wrong += bool(recover(valid, text, before, _TODAY, p)[1])
            stable += restored == 3
            fixed += restored
        rows.append(Replay(p, stable, fixed, wrong, changed, controls))
    return rows


def choose(rows: list[Replay]) -> Intake:
    return max(
        (r for r in rows if not r.wrong),
        key=lambda r: (r.stable, r.fixed, -r.changed, -sum(r.program.model_dump().values())),
    ).program


if __name__ == "__main__":
    import json

    runs = search()
    print(
        json.dumps(
            dict(
                replay=TypeAdapter(list[Replay]).dump_python(runs, mode="json"),
                selected=choose(runs).version(),
            ),
            indent=2,
        )
    )
