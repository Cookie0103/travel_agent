"""在已曝光的必去景点回放中，每次只拿掉一个分支或候选排序。"""

import json
from collections import Counter
from typing import Any

from backend.domain.visit_policy import VisitProgram
from eval.evolve.visit_replay import prefixes, replay
from eval.evolve.visit_search import experiment as search
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT

FROZEN = ROOT / "docs/phase2/evidence/monthly/visits.json"
EXPECTED = {
    "deferred": ["defer"],
    "pace": ["pace"],
    "named": ["omission"],
    "echo": ["echo"],
    "delete": ["hotel"],
    "rank": ["omission", "pace"],
}


def experiment() -> dict[str, Any]:
    program, report = search()
    if report != json.loads(FROZEN.read_text(encoding="utf-8")) or report["fallback"]:
        raise ValueError("无法复现原搜索，停止消融")
    world = prefixes("validation")
    if not program.rank or {tag for tag, _ in program.rules} != EXPECTED.keys() - {"rank"}:
        raise ValueError("冻结动作与消融计划不符")
    full = [replay(x, program).passed for x in world]
    controls = [x.kind == "background" for x in world]
    ablations = {}
    for remove, expected in EXPECTED.items():
        candidate = VisitProgram(
            rules=tuple(rule for rule in program.rules if rule[0] != remove),
            rank=remove != "rank",
        )
        lost: Counter[str] = Counter()
        gained: Counter[str] = Counter()
        for x, passed in zip(world, full, strict=True):
            if replay(x, candidate).passed != passed:
                (lost if passed else gained)[x.kind] += 1
        ablations[remove] = dict(expected_loss=expected, lost=dict(lost), gained=dict(gained))
    background = sum(ok and c for ok, c in zip(full, controls, strict=True))
    return dict(
        scope="retrospective_synthetic_visit_replay",
        source_sha256=file_hash(FROZEN),
        probes=len(world) - sum(controls),
        background=sum(controls),
        full=dict(passed=sum(full) - background, background_passed=background),
        ablations=ablations,
    )


if __name__ == "__main__":
    print(json.dumps(experiment(), indent=2, sort_keys=True))
