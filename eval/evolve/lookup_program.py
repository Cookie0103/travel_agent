"""同状态反事实搜索。仅借用退役轨迹长度和公开题的目标，重试及故障为注入。

不恢复原始检索词，不向模型发请求，不计用户任务通过率或节省的网络调用。
"""

import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from itertools import product

from backend.domain.catalog import Place, PlaceSearchInput, search
from backend.domain.external_data import ExternalAttempt
from backend.domain.schedule_rules import required_places
from backend.services.catalog import CatalogResult
from backend.tools.contracts import ToolResult
from backend.tools.lookup_program import Action, LookupProgram, before_retry
from backend.tools.search_progress import SearchProgress
from backend.tools.travel import catalog_result
from data.import_catalog import load_snapshot
from eval.evolve.journey_learning import ARCHIVE
from eval.v3.phase2_split import Split, frozen_cases
from scripts.live.fortnight_report import calibrate

type Target = tuple[str, str]
type Places = list[dict[str, object]]

ACTIONS: tuple[Action, ...] = ("inherit", "repeat", "probe")
_DISABLED = ExternalAttempt(kind="quota_exhausted", cap_scope="daily", used=0, limit=0)


def targets(split: Split) -> set[Target]:
    # 一处地点在两个公开拆分都可能出现。按目标分桶，一律不复用另一侧目标。
    return {
        (req.city, term)
        for c in frozen_cases(split)
        if c.setup and (req := c.setup.request) and req.city
        for constraint in req.hard_constraints
        for term in required_places(constraint)
        if sha256(f"{req.city}\0{term}".encode()).digest()[0] % 2 == (split == "validation")
    }


def history() -> tuple[int, int]:
    receipts = json.loads((ARCHIVE / "receipts.json").read_bytes())
    row = next(r for r in receipts["batches"] if r["case"] == "ft-return")
    streaks = row["diagnostics"]["A"]["empty_quota_streaks"]
    threshold = calibrate(streaks)
    if threshold is None:
        raise ValueError("退役轨迹不能支持连续空搜假设")
    return threshold, max(int(s["length"]) for s in streaks if s["terminal"])


@dataclass(frozen=True)
class Decision:
    previous: PlaceSearchInput
    receipt: ToolResult
    current: PlaceSearchInput
    protected: bool = True
    denied: bool = True
    expired: bool = False


def decisions(target: Target, places: Places) -> Iterator[Decision]:
    city, term = target
    # 模拟用户附加描述词导致目标未命中。先确认该起点确实为空。
    previous = PlaceSearchInput(city=city, query=f"{term}夜间特别开放")
    if search(places, previous):
        raise ValueError("注入起点意外命中")
    wide = PlaceSearchInput(city=city)
    available = search(places, wide)
    recovery: dict[str, object] = (
        {"op": "omit_query", "requires_user_approval": True} if available else {"op": "report_gap"}
    )
    receipt = catalog_result(
        CatalogResult("places", [], (), recovery=recovery, fallback=_DISABLED),
        summary=True,
    )
    same = Decision(previous, receipt, previous)
    yield replace(same, protected=False)
    # 全城快照无覆盖时，换词仍然没有依据。存在备选时，另一目标需要独立查证。
    yield replace(same, current=PlaceSearchInput(city=city, query=term), protected=bool(available))
    yield replace(same, current=wide)
    yield replace(same, current=previous.model_copy(update={"indoor": True}))
    yield replace(same, current=previous.model_copy(update={"category": "park"}))
    yield replace(same, current=previous.model_copy(update={"city": "神户"}))
    yield replace(same, expired=True)
    yield replace(same, denied=False)
    live_empty = ToolResult(
        {"places": []}, empty=True, data_mode="live", external=ExternalAttempt(attempts=1)
    )
    yield replace(same, receipt=live_empty)
    for external in (
        None,
        ExternalAttempt(kind="not_found_empty"),
        ExternalAttempt(kind="timeout"),
    ):
        yield replace(same, receipt=replace(receipt, external=external))
    if available:
        yield replace(same, current=PlaceSearchInput(city=city, query=str(available[0]["name"])))
        yield replace(same, current=PlaceSearchInput(city=city, query=f"{term}分馆"))


@dataclass(frozen=True)
class Score:
    total: int
    protected: int
    avoided: int
    regressions: int


def replay(
    program: LookupProgram, trials: tuple[Decision, ...], places: Places, threshold: int
) -> Score:
    protected = avoided = regressions = 0
    for trial in trials:

        def probe(args: PlaceSearchInput, case: Decision = trial) -> bool:
            return case.expired or bool(search(places, args))

        # 同一条起点回执，固定阈值和候选都只看决策之前已知的信息。
        fixed = SearchProgress(threshold, probe)
        fixed.observe("search_places", trial.receipt, trial.previous.model_dump())
        if fixed.skip("search_places", trial.current.model_dump()) is not None:
            raise ValueError("单步起点已被固定规则过滤")
        skipped = before_retry(
            program,
            trial.previous,
            trial.receipt,
            trial.current,
            places_blocked=trial.denied,
            snapshot_hit=probe,
        )
        protected += trial.protected
        if skipped is not None:
            regressions += trial.protected
            avoided += not trial.protected
    return Score(len(trials), protected, avoided, regressions)


def pressure(
    program: LookupProgram, first: Decision, places: Places, threshold: int, attempts: int
) -> int:
    """同条件、同一不可用快照的压力回放。长度来自历史，条件并非历史实参。"""

    def probe(args: PlaceSearchInput) -> bool:
        return bool(search(places, args))

    fixed = SearchProgress(threshold, probe)
    executed = 0
    previous = first.previous
    for index in range(attempts):
        current = first.previous.model_copy(update={"query": f"未命中{index}"})
        if executed and before_retry(
            program,
            previous,
            first.receipt,
            current,
            places_blocked=True,
            snapshot_hit=probe,
        ):
            continue
        if fixed.skip("search_places", current.model_dump()) is None:
            fixed.observe("search_places", first.receipt, current.model_dump())
            previous = current
            executed += 1
    return executed


@dataclass(frozen=True)
class Study:
    scope: str
    candidates: int
    rejected: int
    candidate: LookupProgram
    reflection: Score
    validation: Score
    approved_for_review: bool
    attempts: int
    fixed_executed: int
    candidate_executed: int


def experiment() -> Study:
    threshold, attempts = history()
    places = [p.model_dump(mode="json") for p in load_snapshot() if isinstance(p, Place)]
    train = tuple(d for t in sorted(targets("reflection")) for d in decisions(t, places))
    pool = [LookupProgram(*pair) for pair in product(ACTIONS, repeat=2)]
    scores = {p: replay(p, train, places, threshold) for p in pool}
    safe = [p for p in pool if scores[p].regressions == 0]
    # 同分保留最保守的动作。任何反例直接淘汰，验证集只评一次，不重新挑选。
    winner = max(safe, key=lambda p: scores[p].avoided)
    validation = tuple(d for t in sorted(targets("validation")) for d in decisions(t, places))
    verified = replay(winner, validation, places, threshold)
    first = next(d for d in train if not search(places, PlaceSearchInput(city=d.previous.city)))
    return Study(
        scope="synthetic_injection_only",
        candidates=len(pool),
        rejected=len(pool) - len(safe),
        candidate=winner,
        reflection=scores[winner],
        validation=verified,
        approved_for_review=verified.regressions == 0 and verified.avoided > 0,
        attempts=attempts,
        fixed_executed=pressure(LookupProgram(), first, places, threshold, attempts),
        candidate_executed=pressure(winner, first, places, threshold, attempts),
    )


if __name__ == "__main__":
    print(json.dumps(asdict(experiment()), indent=2))
