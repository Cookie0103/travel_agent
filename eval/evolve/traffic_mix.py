"""历史实测回执的流量结构与耐心敏感性分析。没有新增试验或真实成交。"""

import json
import math
from statistics import mean

from eval.evolve.stay_validation import Row, assess, completion
from eval.evolve.stream import STORE
from scripts.live.fortnight_report import require


def credit(arm: Row, deadline: float | None, acceptance: float, exact_nights: bool) -> float:
    """已合规完成的预览按假定保留比例折减。未完成、超时均不删样本。"""
    elapsed = arm["seconds"]
    require(math.isfinite(elapsed) and elapsed >= 0 and 0 <= acceptance <= 1)
    require(deadline is None or (math.isfinite(deadline) and deadline >= 0))
    if not completion(arm) or (exact_nights and not arm["numbers"]):
        return 0.0
    if deadline is not None and elapsed > deadline:
        return 0.0
    return 1.0 if arm["state"] else acceptance


def report() -> Row:
    cohorts = []
    for wave in (20, 21):
        rows = json.loads((STORE / f"wave-{wave}.json").read_bytes())
        stats = assess(wave, rows)
        require((stats["parent"], stats["candidate"]) == (8, 10))
        changes = [row for row in rows if row["mode"] == "apply"]
        require(len(changes) == stats["planned_changes"] == 18)
        cohorts.append(changes)

    def scenario(
        new_share: float,
        deadline: float | None = None,
        retention: float = 1.0,
        nights: bool = False,
    ) -> Row:
        def rate(arm: str) -> float:
            original, fresh = [
                mean(credit(row[arm], deadline, retention, nights) for row in cohort)
                for cohort in cohorts
            ]
            return (1 - new_share) * original + new_share * fresh

        v8, v10 = rate("C"), rate("B")
        return dict(
            new_share=new_share,
            first_reply_deadline_s=deadline,
            click_retention=retention,
            require_nights=nights,
            v8=v8,
            v10=v10,
            delta_per_1000=round((v10 - v8) * 1000, 6),
        )

    return dict(
        waves=[20, 21],
        paired_apply=sum(map(len, cohorts)),
        estimates_real_traffic=False,
        scenarios=[scenario(x) for x in (0, 0.2, 0.5, 0.8, 1)]
        + [scenario(0.5, nights=True)]
        + [scenario(0.5, seconds, 0.8, True) for seconds in (15, 10, 8, 6)],
    )


if __name__ == "__main__":
    print(json.dumps(report(), ensure_ascii=False, indent=2))
