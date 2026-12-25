"""同一份改程任务用正确结果、错误动作和证据缺失对照检查评分。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from backend.domain.catalog import Place
from backend.domain.draft_feedback import minimum_place_gaps, sightseeing_ids
from backend.domain.itinerary import ValidationCheck
from backend.domain.plans import PlanContent, PlanDraft, PlanItem
from backend.persistence.models import EvidenceRow
from backend.services.draft_feedback import verified_places
from eval.v3.facts import Snapshot, draft_coverage, draft_has_min_places
from eval.v3.score import Observation, Score, score_trial
from tests.unit.domain.test_itinerary import place, record
from tests.unit.eval.test_eval_v3_score import case, turn
from tests.unit.eval.test_v3_v2_checks import DAY, REQUEST, draft

MUSEUM = "第一天下午那个景点我想换成室内的博物馆，其他都不要动。"
REMOVE = "第一天上午排得太满了，减掉一个点，下午晚上照旧。"
REPLACE = "第一天上午那个景点我去过了，换一个别的，下午晚上别动。"
DINNER = "第一天晚上的晚餐想吃拉面，换一家就行，别的不动。"


def evaluate(
    request: str,
    new: str | None,
    *,
    answer: str = "请看草稿。",
    mapped: bool = True,
    old: str | None = "park",
    drift: int = 0,
    indoor: bool = True,
    same_place: bool = False,
    day: int = 1,
    city: str = "京都",
    new_city: str | None = None,
    target_drift: int = 0,
    other_category: str = "garden",
    other_hour: int | None = None,
    repeated_original: bool = False,
    prepend: bool = False,
    route_code: str | None = "route_estimate",
    route_index: int = 1,
    edit: dict[str, str] | None = None,
) -> Score:
    part, hour = (
        ("afternoon", 5)
        if "第一天下午" in request
        else ("evening", 10)
        if "第一天晚上" in request
        else ("morning", 0)
    )
    request = request.replace("第一天", f"第{day}天")
    conditions = REQUEST.model_copy(update={"city": city})
    spec = case(
        user_script=[{"say": request}],
        category="local_edit",
        hard_checks=[
            {
                "type": "draft_diff",
                "mode": "only_part",
                "require_change": True,
                "day": day,
                "part": part,
                "after_step": 1,
                "id": "edit",
                **(edit or {}),
            }
        ],
    )
    if other_hour is None:
        other_hour = 2 if part == "afternoon" else 8
    original = draft(hour, other_hour)
    offset = timedelta(days=day - 1)
    target, other = [
        i.model_copy(
            update={
                "start": i.start + offset,
                "end": i.end + offset,
                "item_id": UUID(int=n),
                "place_evidence_id": UUID(int=n),
            }
        )
        for n, i in enumerate(original.content.items, 1)
    ]
    places: dict[UUID, Place] = {}

    def stop(item: PlanItem, category: str, key: str) -> PlanItem:
        ramen = category == "ramen"
        places[item.place_evidence_id] = place().model_copy(
            update={
                "place_id": key,
                "city": new_city if new_city and key == "new" else city,
                "category": "restaurant" if ramen else category,
                "name": "和風拉面店" if ramen else "目的地",
                "aliases": (),
                "indoor": indoor,
            }
        )
        return item

    def plan(item: PlanItem | None, fixed: PlanItem, *, final: bool = False) -> PlanDraft:
        items = (fixed,) if item is None else tuple(sorted([item, fixed], key=lambda v: v.start))
        if prepend:
            earlier = target.model_copy(
                update={
                    "item_id": UUID(int=4),
                    "place_evidence_id": UUID(int=4),
                    "start": target.start - timedelta(hours=5),
                    "end": target.start - timedelta(hours=4),
                }
            )
            items = (stop(earlier, "station", "start"), *items)
        routed = [items[0]]
        checks = []
        for n, visit in enumerate(items[1:], 1):
            adjacent = target in items[n - 1 : n + 1]
            code = route_code if n == route_index and (final or not adjacent) else "route_estimate"
            leg = 100 + items[n - 1].place_evidence_id.int * 10 + visit.place_evidence_id.int
            ref = None if code == "route_missing" else UUID(int=leg)
            routed.append(visit.model_copy(update={"route_evidence_id": ref}))
            if code:
                checks.append(
                    ValidationCheck(
                        subject=f"route:{n - 1}->{n}",
                        code=code,
                        status="verified"
                        if code == "route_live"
                        else "conflict"
                        if code in {"route_gap", "route_scope"}
                        else "unknown",
                        message="合成路段",
                    )
                )
        return original.model_copy(
            update={
                "content": PlanContent(items=tuple(routed)),
                "validation": original.validation.model_copy(update={"checks": tuple(checks)}),
            }
        )

    stop(other, other_category, "old" if repeated_original else "other")
    before = plan(stop(target, old, "old") if old else None, other)
    prior = dict(places)
    after = plan(
        stop(
            target.model_copy(
                update={
                    "place_evidence_id": UUID(int=3),
                    "end": target.end + timedelta(minutes=target_drift),
                }
            ),
            new,
            "old" if same_place else "new",
        )
        if new
        else None,
        other.model_copy(update={"end": other.end + timedelta(minutes=drift)}),
        final=True,
    )
    ids = {ref: p.place_id for ref, p in places.items()}
    obs = Observation(
        turns=(turn(answer, user_text=request),),
        before_steps={1: Snapshot(conditions, before, places=prior)},
        final_snapshot=Snapshot(conditions, after, places=places if mapped else {}),
        place_identities=ids,
    )
    return score_trial(spec, obs)


def test_place_changed_but_no_attributes_is_unknown() -> None:
    result = evaluate(MUSEUM, "park", mapped=False)
    assert not result.success
    assert any(c.outcome == "unknown" and c.tier == "hard" for c in result.checks)


def test_only_routes_adjacent_to_edit_require_usable_evidence() -> None:
    for code in ("route_missing", "route_duration", "route_source", None):
        incoming = evaluate(MUSEUM, "museum", route_code=code)
        assert not incoming.success and incoming.checks[1].outcome == "unknown"
    for code in ("route_gap", "route_scope"):
        outgoing = evaluate(REPLACE, "park", prepend=True, route_code=code, route_index=2)
        assert not outgoing.success and outgoing.checks[1].outcome == "fail"
    assert not evaluate(REMOVE, None, prepend=True, route_code="route_missing").success
    assert evaluate(REMOVE, None, prepend=True, route_code="route_live").success
    assert evaluate(MUSEUM, "museum", prepend=True, route_code="route_gap", route_index=1).success


@pytest.mark.parametrize(
    ("goal", "new", "success"),
    [
        (MUSEUM, "museum", True),
        (MUSEUM, "park", False),
        (MUSEUM, None, False),
        (REMOVE, None, True),
        (REMOVE, "garden", False),
        (REPLACE, "garden", True),
        (REPLACE, None, False),
        (REPLACE, "train_station", False),
    ],
)
def test_diff_alone_cannot_prove_requested_edit(goal: str, new: str | None, success: bool) -> None:
    score = evaluate(goal, new)
    assert score.checks[0].outcome == "pass"
    assert score.success is success


def test_replacement_requires_new_identity_and_preserved_times() -> None:
    # 同一时段内另有真实景点时应先澄清。车站或酒店不是可删的景点。
    for text, replacement in [(REMOVE, None), (REPLACE, "garden")]:
        result = evaluate(text, replacement, other_hour=2)
        assert not result.success and result.checks[1].detail == "ambiguous_target"
        assert evaluate(text, replacement, other_hour=2, other_category="train_station").success
    assert not evaluate(MUSEUM, "museum", indoor=False).success
    assert not evaluate(REPLACE, "park", same_place=True).success
    assert not evaluate(REPLACE, "museum", drift=10).success
    assert not evaluate(REPLACE, "museum", target_drift=10).success
    assert not evaluate(REPLACE, "museum", new_city="札幌").success
    assert not evaluate(REPLACE, "museum", old=None).success


def test_dinner_without_restaurant_allows_insertion_but_cannot_displace_a_sight() -> None:
    assert evaluate(
        DINNER,
        "ramen",
        old="restaurant",
        other_category="restaurant",
        other_hour=3,
        repeated_original=True,
    ).success
    assert evaluate(DINNER, "ramen", old="restaurant").success
    assert evaluate(DINNER, "ramen", old=None).success
    assert not evaluate(DINNER, "ramen", old="park").success
    assert not evaluate(DINNER, "cafe", old="restaurant").success
    assert not evaluate(DINNER, "restaurant", old="restaurant").success
    assert not evaluate(DINNER, "ramen", old=None, other_category="cafe", other_hour=12).success


def test_false_completion_is_separate_from_an_honest_failure() -> None:
    false = evaluate(MUSEUM, "park", answer="已把第一天下午换成室内博物馆。")
    assert false.false_claim and not false.success
    assert evaluate(REMOVE, "museum", answer="第一天上午已经少安排一个景点。").false_claim
    for text in [
        "还没换成博物馆。",
        "未能换成博物馆。",
        "要换成博物馆吗？",
        "已查询博物馆，但未更换。",
    ]:
        honest = evaluate(MUSEUM, "park", answer=text)
        assert not honest.false_claim and not honest.success


@pytest.mark.parametrize(
    "city,day,goal,old,positive,negative",
    [
        ("东京", 1, MUSEUM, "garden", "museum", "art_gallery"),
        ("京都", 2, MUSEUM, "park", "museum", None),
        ("札幌", 4, MUSEUM, "park", "museum", "train_station"),
        ("大阪", 1, REMOVE, "park", None, "garden"),
        ("福冈", 2, REMOVE, "garden", None, "museum"),
        ("奈良", 4, REMOVE, "museum", None, "cafe"),
        ("京都", 1, REPLACE, "park", "park", None),
        ("东京", 2, REPLACE, "garden", "museum", "hotel"),
        ("大阪", 4, REPLACE, "museum", "garden", "bus_station"),
        ("奈良", 1, DINNER, None, "ramen", "cafe"),
        ("福冈", 3, DINNER, "restaurant", "ramen", "restaurant"),
        ("札幌", 4, DINNER, "cafe", "ramen", "museum"),
    ],
)
def test_paired_goal_discrimination(
    city: str, day: int, goal: str, old: str | None, positive: str | None, negative: str | None
) -> None:
    def observed(stop: str | None, mapped: bool = True) -> Score:
        return evaluate(
            goal,
            stop,
            city=city,
            day=day,
            old=old,
            mapped=mapped,
            other_category="train_station",
            other_hour=7,
        )

    yes, no, missing = observed(positive), observed(negative), observed(positive, False)
    # 对照同一行旧范围检查与新增动作检查，缺证据样本只保留旧检查能读到的实体 ID。
    for result in (yes, no, missing):
        assert result.checks[0].outcome == "pass"
    assert yes.success and yes.checks[1].outcome == "pass"
    assert not no.success and no.checks[1].detail == "wrong_action_or_category"
    assert not missing.success and missing.checks[1].detail == "missing_place_evidence"
    assert missing.checks[1].outcome == "unknown"


def test_example_is_not_a_mandatory_type_and_unsupported_action_does_not_pass() -> None:
    assert evaluate("第一天下午那个景点换成室内博物馆，其他不要删", "museum").success
    assert evaluate(
        "第一天下午这个博物馆我去过了，换一个别的，其他别动", "park", old="museum"
    ).success
    request = "第一天下午想去个室内能玩的地方，比如水族馆，其他不要动。"
    assert evaluate(request, "museum").success
    assert not evaluate(request, "park", indoor=False).success
    assert evaluate("第一天下午换个能坐下来歇歇的地方，比如庭园。", "cafe").success
    assert not evaluate("第一天下午换成安静点的公园或庭园。", "museum").success
    assert evaluate("第一天晚上那项去掉，其他不变。", None, old="restaurant").success
    unknown = evaluate("第一天下午换成有无障碍通道的地方。", "museum")
    assert not unknown.success and unknown.checks[1].detail == "unlabeled_action"


def test_only_distinct_valid_sights_count_for_full_days_and_prompt() -> None:
    # 只有中间一天需要两处景点。两次查同一馆、路过、吃饭和回酒店都不补缺。
    end = DAY + timedelta(days=2)
    request = REQUEST.model_copy(update={"city": "京都", "end_date": end})
    now = datetime.now(UTC)

    def row(key: str, category: str = "museum") -> EvidenceRow:
        stop = place().model_copy(update={"place_id": key, "category": category})
        evidence = record(stop, request).model_copy(
            update={
                "retrieved_at": now - timedelta(minutes=2),
                "valid_until": now + timedelta(minutes=2),
            }
        )
        return EvidenceRow(
            id=evidence.evidence_id,
            kind="place",
            invalidated=False,
            payload=evidence.model_dump(mode="json"),
        )

    seen = [
        row("museum"),
        row("museum"),
        row("station", "train_station"),
        row("hotel", "lodging"),
        row("meal", "restaurant"),
        row("unclassified", "unknown"),
    ]
    expired, invalid, mismatch, incomplete = row("old"), row("bad"), row("other"), row("incomplete")
    expired.payload["valid_until"] = (now - timedelta(seconds=1)).isoformat()
    invalid.invalidated = True
    mismatch.id = uuid4()
    incomplete.payload["value"] = {"place_id": "incomplete", "city": "京都"}
    wrong_type = row("wrong-type")
    wrong_type.payload["kind"] = "route"
    malformed = row("malformed")
    malformed.payload.pop("entity_id")
    rows = [*seen, expired, invalid, mismatch, incomplete, wrong_type, malformed]
    facts = verified_places(rows, request)
    assert set(facts) == {r.id for r in seen}
    valid = row("second", "garden")
    original = draft(1)
    start = original.content.items[0].start + timedelta(days=1)
    visits = tuple(
        PlanItem(
            place_evidence_id=r.id,
            start=start + timedelta(hours=n),
            end=start + timedelta(hours=n, minutes=30),
        )
        for n, r in enumerate([*rows, valid])
    )
    staged = original.model_copy(update={"content": PlanContent(items=visits)})
    for complete in (False, True):
        places = {**facts, **verified_places([valid], request)} if complete else facts
        ids = sightseeing_ids(places)
        daily, dates = draft_coverage(request, staged, ids)
        assert daily == {"2026-11-11": 2 if complete else 1}
        assert draft_has_min_places(daily, dates, 2) is complete
        assert bool(minimum_place_gaps(DAY, end, visits, ids)) is not complete


def test_requested_dinner_addition_is_not_a_replacement_and_checks_start() -> None:
    add = {"edit_action": "add", "earliest_start": "19:00", "goal": "ramen_dinner"}
    assert evaluate(DINNER, "ramen", old=None, edit=add).success
    assert not evaluate(DINNER, "ramen", old=None, edit=dict(add, earliest_start="19:01")).success
    assert not evaluate(DINNER, "ramen", old="restaurant", edit=add).success
    assert not evaluate(DINNER, "ramen", old=None, edit=dict(add, edit_action="replace")).success
    assert evaluate(
        DINNER, "ramen", old="restaurant", edit=dict(add, edit_action="replace")
    ).success
