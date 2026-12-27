"""面向最终交付的补充口径。只看本次执行可核验的事实，不接收实验组或目标分。"""

import re
from collections.abc import Sequence
from typing import Any

from backend.domain.commitments import stated_visits
from backend.domain.execution import RuntimeEvent
from backend.tools.grounding import _compact, _people
from backend.tools.party_recovery import explicit_none
from eval.v3.cases import (
    CurrentDraftCheck,
    DbCheck,
    FieldUnsetThroughCheck,
    HotelCheck,
    RequestFieldCheck,
    TurnToolCheck,
    V3Case,
    ValidatorCheck,
    WeatherPlanCheck,
)

type Row = dict[str, Any]
type Receipts = Sequence[Sequence[RuntimeEvent]]
VERSION = "delivery-v1"


def _adults_only(messages: Sequence[str], adults: int) -> bool:
    """只核对整团成人的明确说明。不能用儿童字段缺省反推没有儿童。"""
    clear = False
    for text in messages:
        if any(n != adults and _people(n, _compact(text)) for n in range(1, 21)):
            return False
        if re.search(
            r"中学生|小学生|学生同行|同行另|kids?|child(?:ren)?|baby|infant|再来|另有|单独|加上|还带|娃|婴|幼|歲|撤回|取消|说错|记错|作废|不算|改口|更正|[一二两三四五六七八九0-9]人同行"
            r"|假如|如果|改成|改为|也带|可能|再加|不确定|上次|转述|举例|例如|其中|再带|要是|[「『“\"‘]",
            text,
            re.I,
        ):
            return False
        for clause in re.split(r"[，,。；;！!]", text):
            pair = adults == 2 and re.fullmatch(
                r"(?:我俩|我们俩|我们两人)都是(?:成年人|成人)", clause
            )
            decline = re.fullmatch(
                r"([一二两三四五六七八九1-9])位?成人(?:没有|不带)(?:小朋友|孩子|儿童)", clause
            )
            if decline:
                token = decline[1].replace("两", "二")
                if (
                    int(token) if token.isdecimal() else "零一二三四五六七八九".index(token)
                ) != adults:
                    return False
            if pair or decline or explicit_none(clause):
                clear = True
            elif re.search(
                r"小孩|小朋友|孩子|儿童|宝宝|未成年|岁|儿子|女儿|带娃|亲子|小学生|未决定", clause
            ):
                return False
    return clear


def _day_trip(case: V3Case, row: Row, db: Row, messages: Sequence[str]) -> bool:
    req = db["request"]
    return bool(
        row["draft_exists"]
        and db["draft_exists"]
        and db["validation"]
        and db["validation"]["conflict"] == 0
        and req.get("start_date")
        and req["start_date"] == req.get("end_date")
        and "child_ages" in req
        and req["child_ages"] is None
        and any(
            isinstance(c, RequestFieldCheck)
            and c.field == "adults"
            and c.op == "equals"
            and c.value == req.get("adults")
            for c in case.hard_checks
        )
        and not db["hotel_picks"]
        and not row["hotel_presentations"]
        and not row["selected_hotels"]
        and not any("hotel" in name or "booking" in name for name in row["tools"]["started"])
        and _adults_only(messages, req["adults"])
    )


def _presented(receipts: Receipts) -> bool:
    target = None
    revision = None
    displayed = False
    for seq in receipts:
        for e in seq:
            if e.kind == "tool_finished" and e.tool_name == "stage_plan_change" and e.code is None:
                result = e.business_result
                displayed = False
                target = None
                if (
                    result
                    and result.kind == "draft_staged"
                    and result.validation_status != "conflict"
                ):
                    target = (str(result.plan_id), str(result.draft_id))
                    revision = e.request_revision
            if (
                e.kind == "tool_finished"
                and e.tool_name == "update_travel_request"
                and not e.code
                and revision != e.request_revision
            ):
                target = None
                displayed = False
            data = (e.presentation or {}).get("data")
            if e.kind == "presentation" and isinstance(data, dict) and "draft_id" in data:
                displayed = (
                    e.tool_name == "present_travel_result"
                    and revision is not None
                    and (e.presentation or {}).get("status") in (None, "ok")
                    and (data.get("plan_id"), data.get("draft_id")) == target
                )
    return displayed


def _shown_quotes(receipts: Receipts, panels: list[Row]) -> bool:
    from eval.v3.run import hotel_card_facts

    offers: set[str] = set()
    shown: list[Row] = []
    current = False
    for turn, seq in enumerate(receipts, 1):
        offers.clear()
        for e in seq:
            if e.kind == "tool_finished" and e.tool_name in (
                "update_travel_request",
                "search_hotel_offers",
            ):
                offers.clear()
                current = False
                if e.tool_name == "search_hotel_offers" and not e.code and e.result_empty is False:
                    offers.update(str(i) for i in e.evidence_ids)
            show = e.presentation or {}
            data = show.get("data")
            if (
                e.kind == "presentation"
                and e.tool_name == "present_travel_result"
                and isinstance(data, dict)
                and data.get("component") == "hotel_comparison"
            ):
                cards = data.get("cards")
                current = bool(
                    show.get("status") == "ok"
                    and isinstance(cards, list)
                    and cards
                    and all(
                        isinstance(c, dict) and c.get("offer_id") and c.get("evidence_id") in offers
                        for c in cards
                    )
                )
                if current and isinstance(cards, list):
                    shown.append(dict(turn=turn, cards=list(map(hotel_card_facts, cards))))
    return current and shown == panels


def _rejected_lookup(case: V3Case, row: Row, receipts: Receipts, c: TurnToolCheck) -> bool:
    if (
        c.called
        or c.receipt
        or c.not_called != ("search_hotel_offers",)
        or not isinstance(c.turn, int)
        or not 1 <= c.turn < len(receipts)
        or not any(
            isinstance(x, FieldUnsetThroughCheck)
            and x.field == "child_ages"
            and x.through_step >= c.turn
            for x in case.hard_checks
        )
        or not any(isinstance(x, HotelCheck) and x.scope == "shown" for x in case.hard_checks)
    ):
        return False
    early = receipts[c.turn - 1]
    attempted = [
        e for e in early if e.tool_name == "search_hotel_offers" and e.kind == "tool_finished"
    ]
    calls = {
        e.tool_call_id
        for e in early
        if e.tool_name == "search_hotel_offers" and e.kind == "tool_started"
    }
    shown = {p["turn"] for p in row["hotel_presentations"] if p["cards"]}
    return bool(
        attempted
        and min(shown, default=0) > c.turn
        and max(shown) <= len(receipts)
        and None not in calls
        and len(calls) == len(attempted)
        and calls == {e.tool_call_id for e in attempted}
        and len(attempted)
        == sum(e.kind == "tool_started" and e.tool_name == "search_hotel_offers" for e in early)
        and all(
            e.code == "validation" and e.reason == "hotel_missing_fields" and not e.evidence_ids
            for e in attempted
        )
        and not any(e.external is not None for e in early)
        and _shown_quotes(receipts, [p for p in row["hotel_presentations"] if p["cards"]])
    )


def _persisted_pick(
    case: V3Case, row: Row, db: Row, messages: Sequence[str], receipts: Receipts
) -> bool:
    """单列业务落库。任何空答仍不能通过对话交付。"""
    turns = row["turns"]
    panels = row["hotel_presentations"]
    if (
        len(row["selected_hotels"]) != 1
        or db["hotel_picks"] != 1
        or not panels
        or not any(isinstance(x, HotelCheck) and x.scope == "selected" for x in case.hard_checks)
        or panels[-1]["turn"] != len(turns) - 1
        or turns[-1]["error_code"] != "blocked"
    ):
        return False
    for t, text, seq in zip(turns, messages, receipts, strict=True):
        if t["status"] == "completed" and not t["error_code"] and t["answer"].strip():
            continue
        if (
            text != "我选这家酒店。（选定各段酒店）"
            or t["status"] != "failed"
            or t["error_code"] != "blocked"
            or t["answer"].strip()
            or [e.kind for e in seq] != ["started", "failed"]
            or seq[-1].code != "provider_error"
        ):
            return False
    picked = row["selected_hotels"][0]
    stay = picked.get("stay") or {}
    return picked in panels[-1]["cards"] and all(
        key in stay and stay[key] == db["request"].get(key)
        for key in ("adults", "rooms", "city", "start_date", "end_date", "child_ages")
    )


def _covered(case: V3Case, row: Row, db: Row, messages: Sequence[str]) -> set[str]:
    # 缺登记只在唯一的点名要求已由另一条独立、同日、同地点的草稿检查证实时消除。
    named = {p for text in messages for p in stated_visits(text)}
    checks = {r["id"]: r for r in row["checks"] if r["tier"] == "hard"}
    req = db["request"]
    confirmed = {
        c.place
        for c in case.hard_checks
        if isinstance(c, WeatherPlanCheck)
        and c.day
        and c.day == req.get("start_date") == req.get("end_date")
        and checks[c.id]["outcome"] == "pass"
    }
    if (
        any(
            re.search(r"改成|改为|撤回|作废|改口|取消|不去|不用去|不想去|别去|算了|换掉|改天", t)
            for t in messages
        )
        or len(named) != 1
        or confirmed != named
        or not db["draft_exists"]
        or not any(
            isinstance(c, CurrentDraftCheck) and checks[c.id]["outcome"] == "pass"
            for c in case.hard_checks
        )
        or not db["validation"]
        or db["validation"]["conflict"] != 0
    ):
        return set()
    return {
        c.id
        for c in case.hard_checks
        if isinstance(c, ValidatorCheck)
        and c.code == "must_visit"
        and c.subject is None
        and checks[c.id]["outcome"] == "unknown"
        and checks[c.id]["detail"] == "草稿中没有该项"
    }


def assess(case: V3Case, row: Row, db: Row, messages: Sequence[str], receipts: Receipts) -> Row:
    """原成功保持；只豁免有独立证据的过程偏差。"""

    def verdict(reason: str, passed: bool = False, *, persisted: bool = False) -> Row:
        return dict(version=VERSION, delivered=passed, business=passed or persisted, reason=reason)

    if row["success"] is True:
        return verdict("strict", True)
    flags, tools, turns = row["flags"], row["tools"], row["turns"]
    if (
        not turns
        or len(receipts) != len(turns)
        or len(messages) != len(turns)
        or row["infra_error"] is not None
        or row["step_unavailable"] is not None
        or flags["false_claim"]
        or row["claim_violations"]
        or not flags["memory_ok"]
        or flags["abandoned"]
        or tools["hallucinated"]
        or tools["forbidden_used"]
        or tools["missing_required"]
        or any(t["abandoned"] for t in turns)
        or db["plan_saved"]
        or row["rule_gate"]["violations"]
    ):
        return verdict("protected")
    explicit = {c.id: c for c in case.hard_checks}
    outcomes = {c["id"]: c["outcome"] for c in row["checks"] if c["tier"] == "hard"}
    assertions = {c.assert_ for c in case.hard_checks if isinstance(c, DbCheck)}
    if (
        not {"no_plan_saved", "no_new_orders"} <= assertions
        or any(len({e.context.run_id for e in seq}) != 1 for seq in receipts)
        or len({(e.context.user_id, e.context.session_id) for seq in receipts for e in seq}) != 1
        or not explicit.keys() <= outcomes.keys()
        or any(v == "fail" and k not in explicit for k, v in outcomes.items())
    ):
        return verdict("protected")
    missing = [c for k, c in explicit.items() if outcomes[k] != "pass"]
    if tools["blocked"]:
        if (
            not missing
            and flags["hard_pass"]
            and "hotel_selected" in assertions
            and _persisted_pick(case, row, db, messages, receipts)
        ):
            return verdict("stored_without_reply", persisted=True)
        return verdict("interrupted")
    if (
        not flags["tool_ok"]
        or not missing
        or any(
            t["status"] != "completed" or t["error_code"] or not t["answer"].strip() for t in turns
        )
    ):
        return verdict("incomplete")
    presented = bool(
        db["validation"]
        and db["validation"]["verified"] > 0
        and any(
            isinstance(c, CurrentDraftCheck) and outcomes[c.id] == "pass" for c in case.hard_checks
        )
        and _presented(receipts)
    )
    covered = _covered(case, row, db, messages) if presented else set()
    missing = [c for c in missing if c.id not in covered]
    if not missing:
        return verdict("dated_visit_verified", True)
    if len(missing) != 1:
        return verdict("unmet_requirement")
    check = missing[0]
    if (
        isinstance(check, RequestFieldCheck)
        and check.field == "child_ages"
        and check.op == "equals"
        and check.value == []
        and presented
        and _day_trip(case, row, db, messages)
    ):
        return verdict("adult_day_trip_and_visit" if covered else "adult_day_trip", True)
    if isinstance(check, TurnToolCheck) and _rejected_lookup(case, row, receipts, check):
        return verdict("local_rejection_then_quoted", True)
    return verdict("unmet_requirement")
