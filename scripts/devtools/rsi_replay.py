"""在三个固定提交上注入同一种字段遗漏。无需模型、数据库或远端服务。"""

import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

TODAY = date(2026, 10, 24)
PREFIX = "去京都，12月1号到3号，两位成人，一间房。"
PROBES: dict[str, tuple[str, tuple[int, ...] | None]] = {
    "none": ("没有小孩。", ()),
    "age": ("带一个6岁的孩子。", (6,)),
    "none_preference": ("没有小孩。喜欢咖啡馆。", ()),
    "age_preference": ("带一个6岁的孩子。喜欢咖啡馆。", (6,)),
    "unknown": ("", None),
    "conflict": ("没有小孩。带一个6岁的孩子。", None),
    "quote": ("朋友说他们没有小孩。", None),
    "conditional": ("如果带一个6岁的孩子，价格会变吗？", None),
}


def replay(mode: str) -> dict[str, Any]:
    from backend.domain.travel_request import (
        ConversationRequestPatch,
        TravelRequest,
        apply_request_patch,
    )

    fields = dict(city="京都", adults=2, rooms=1, start_date="2026-12-01", end_date="2026-12-03")
    patch = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": fields})
    current = TravelRequest()
    original, _ = apply_request_patch(current, patch, TODAY)
    if original.hotel_requirements() != ("child_ages",):
        raise ValueError("对照必须只缺儿童信息")
    version = None
    results = {}
    for key, (suffix, expected) in PROBES.items():
        text = PREFIX + suffix
        proposal = patch
        if mode == "intake":
            from backend.tools.intake import Intake, recover

            policy = Intake(whole=True, child=True, stay=True, rooms=True)
            version = policy.version()
            proposal, _ = recover(patch, text, current, TODAY, policy)
        elif mode == "party":
            from backend.tools.party_recovery import Action, recover_party
            from backend.tools.party_recovery import version as party_version

            actions: tuple[Action, ...] = ("no_children", "age_in_trip")
            version = party_version(actions)
            proposal, _ = recover_party(patch, text, current, actions, today=TODAY)
        elif mode != "baseline":
            raise ValueError("未知策略")
        state, _ = apply_request_patch(current, proposal, TODAY)
        if (
            state.model_copy(update={"child_ages": None}) != original
            or patch.explicit_fields != proposal.explicit_fields
        ):
            raise ValueError("干预改变了其他条件或授权字段")
        if state.child_ages is None:
            results[key] = "abstain"
        elif state.child_ages == expected and not state.hotel_requirements():
            results[key] = "correct"
        else:
            results[key] = "wrong"
    return dict(version=version, outcomes=results)


def experiment() -> dict[str, Any]:
    # 在临时目录启动独立解释器，防止旧代码读到当前工作树的模块。
    root = Path(__file__).resolve().parents[2]
    reports = {}
    for filename, arm, mode in (
        ("reliability18", "legacy", "baseline"),
        ("quartet", "on", "intake"),
        ("link", "on", "party"),
    ):
        path = root / f"docs/phase2/evidence/monthly/{filename}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        registration = doc.get("registration", doc)
        revision = registration["revisions"][arm]
        if not re.fullmatch("[a-f0-9]{40}", revision):
            raise ValueError("回放必须使用登记的完整提交号")
        with tempfile.TemporaryDirectory() as folder:
            blob = subprocess.check_output(["git", "archive", revision, "--", "backend"], cwd=root)
            with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
                archive.extractall(folder, filter="data")
            runs = {}
            for variant in dict.fromkeys(("baseline", mode)):
                output = subprocess.check_output(
                    [sys.executable, "-B", "-E", "-s", "-X", "utf8", "-", variant],
                    input=Path(__file__).read_bytes(),
                    cwd=folder,
                )
                run = json.loads(output)
                if (
                    variant != "baseline"
                    and run["version"] != registration["versions"][arm][variant]
                ):
                    raise ValueError("候选与预登记版本不符")
                runs[variant] = run
            reports[revision] = runs
    return dict(
        scope="synthetic_child_ages_only",
        excluded=["model", "revision_link", "end_to_end_scoring"],
        revisions=reports,
    )


if __name__ == "__main__":
    if __file__ == "<stdin>":
        print(json.dumps(replay(sys.argv[1])))
    else:
        print(json.dumps(experiment(), indent=2))
