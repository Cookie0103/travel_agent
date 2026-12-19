"""用已结束的改期实测学习下一次操作选择，不提供旅客、地点、日期或正确回答。"""

import json
from typing import Any

from eval.evolve.stream import STORE, propose
from eval.evolve.stream_metrics import check_wave
from scripts.live.fortnight_report import require
from scripts.live.stream import policy


def completed(wave: int = 15) -> list[dict[str, Any]]:
    require(wave in (15, 16))
    arms = "BT" if wave == 15 else "BC"
    rows = json.loads((STORE / f"wave-{wave}.json").read_bytes())
    audit = json.loads((STORE / f"audit-{wave}.json").read_bytes())
    require(len(rows) == 24 and len(audit) == 48)
    details = {(r["index"], r["arm"]): r for r in audit}
    check_wave(wave, rows)
    require(
        len(details) == len(audit) and set(details) == {(i, arm) for i in range(24) for arm in arms}
    )
    observations = []
    for x in rows:
        for arm in arms:
            detail = details[x["index"], arm]
            result = x[arm]
            require(x["wave"] == wave and x["mode"] == detail["mode"])
            observations.append(
                dict(
                    task=x["mode"],
                    arm="prior" if arm == "B" else ("tools" if wave == 15 else "reference"),
                    opening=detail["first_mode"],
                    requests=result["requests"],
                    seconds=result["seconds"],
                    operations=result["actions"],
                    confirmed=result.get("confirmed_state", False),
                    current_correct=result["state"],
                    night_counts=result["numbers"],
                    delivered=result["delivered"],
                    strict=result["ok"],
                )
            )
            if wave == 16:
                observations[-1]["auto_presented"] = result["visitor"] != "none"
    return observations


def learn(wave: int = 15) -> None:
    version, parent = {15: (8, 3), 16: (10, 8)}[wave]
    path = STORE / f"v{version}.json"
    if path.exists():
        raise FileExistsError(path)
    propose(path, policy(parent), completed(wave))
