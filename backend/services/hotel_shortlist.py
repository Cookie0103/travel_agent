"""在已核对的同段报价中选榜。基准顺序来自用户优先级和既有酒店排序。"""

import re
from collections.abc import Sequence
from itertools import permutations
from typing import Any

from backend.domain.hotel_commerce import Candidate, Scorecard, score
from backend.domain.hotel_ranking import Priority, nightly_jpy
from backend.domain.hotel_terms import TERMS_VERSION
from backend.domain.rakuten_links import normalize_name, rakuten_hotel_numbers
from backend.domain.room_choices import KNOWN_CHOICES, canonical_choice, recognized_room_choices
from backend.domain.schedule_rules import ROOM_REQUIREMENTS, room_choice_verdict
from backend.domain.travel_request import TravelRequest
from backend.services.hotel_commerce import DisplayScoring, _basket, _lodging_budget

SELECTION_VERSION = "hotel-shortlist-v2"
type Card = dict[str, Any]
_NUMBERS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6}
_COUNT = re.compile(
    r"(?:推荐|列出|给我|对比|比较|看看|展示|想看|找|选|看|挑|前|只要|要)"
    r"\s*(?:最[好便宜]{1,2}的?)?\s*([1-9一二两三四五六])\s*家"
)
_ALL = re.compile(
    r"(?:全部|所有|全都|这几家|这[一二两三四五六\d]家|上述|这两间|都(?:列|给我看|展示|要看))"
)
_HOTEL_REQUIREMENT = re.compile(
    r"酒店|住宿|房型|床型|早餐|退款|取消|无障碍|禁烟|无烟|双床|大床|车站|评分"
)


_NONHOTEL_COUNT = re.compile(r"^(?:寿司|拉面|餐|饭|咖啡|烤肉|居酒|景点|商店|店铺|书店)")
_NEGATED = re.compile(r"不(?:用|看|要|需要|必|想)\s*$")


_HOTEL_COMPARISON = re.compile(
    r"(?:酒店|旅馆|住宿|房型|房价|报价)[^，,。！？;；\n]{0,14}(?:比较|对比|比价|比一比|比了)"
    r"|(?:比较|对比|比一比)[^，,。！？;；\n]{0,14}(?:酒店|旅馆|住宿|房型|房价|报价)"
)
_OTHER_PRICES = re.compile(r"机票|车票|门票|餐厅|餐馆|寿司")
_NO_COMPARE = re.compile(
    r"(?:不用|不必|不需要|无需|不想|不要|取消).{0,4}(?:比较|对比|比价|比比价|比了)|不比了"
)


def display_scope(
    texts: Sequence[str], listed: Sequence[Card], *, criterion: bool = False
) -> tuple[str, int, set[str]]:
    for statement in texts:
        comparison: bool | None = None
        # 先听同轮最后的修订；酒店比较被取消后，更早轮次的数量/全量不再沿用。
        for clause in reversed(re.split(r"[，,。！？;；\n]", statement)):
            explicit_hotel = _HOTEL_COMPARISON.search(clause)
            other_object = _OTHER_PRICES.search(clause)
            price_comparison = re.search(r"比比?价", clause) and not other_object
            cancelled = _NO_COMPARE.search(clause)
            if cancelled and (explicit_hotel or price_comparison):
                if comparison is None:
                    comparison = False
                break
            if comparison is None and (explicit_hotel or price_comparison):
                comparison = True
            if re.search(r"比较|对比|只看|只要|想看|展示|列出", clause):
                wanted = normalize_name(clause)
                numbers = set(rakuten_hotel_numbers(clause)) if "rakuten.co.jp" in clause else set()
                named = set()
                for card in listed:
                    name = str(card.get("hotel_name") or "")
                    if card.get("data_mode") == "fixture":
                        name = name.removesuffix("（模拟）")
                    if (name and normalize_name(name) in wanted) or str(
                        card["hotel_id"]
                    ) in numbers:
                        named.add(str(card["hotel_id"]))
                if named:
                    return "named", len(named), named
            all_match = _ALL.search(clause)
            if (
                all_match
                and not _NEGATED.search(clause[: all_match.start()])
                and re.search(r"酒店|住宿|报价|套餐|家|对比|比较", clause)
            ):
                return "all", len(listed), set()
            if match := _COUNT.search(clause):
                if _NONHOTEL_COUNT.search(clause[match.end() :].lstrip()) or _NEGATED.search(
                    clause[: match.start()]
                ):
                    continue
                n = match[1]
                return "count", int(n) if n.isdigit() else _NUMBERS[n], set()
        # 明说要按条件比价时展示本次合格比较项。泛泛推荐仍取前三，数量和点名优先。
        if comparison is False:
            return "default", 3, set()
        if comparison and criterion:
            return "comparison", 6, set()
    return "default", 3, set()


def selection_diagnostic(registry_version: str | None = None) -> dict[str, Any]:
    return {
        "policy_version": SELECTION_VERSION,
        "terms_version": TERMS_VERSION,
        "parameter_version": registry_version,
        "ordinal_base": 1,
        "groups": [],
    }


_BREAKFAST = {"含早餐", "含早", "必须含早餐", "住宿必须含早餐", "酒店必须含早餐", "酒店须含早餐"}
_REFUND = {"可退款", "可免费取消", "必须可退款", "必须可免费取消", "酒店必须可免费取消"}


def _requires_breakfast(texts: Sequence[str]) -> bool:
    for text in texts:
        if re.search(
            r"(?:不用|不必|不要求|无需|不需要|不一定要?|不强求|不是必须)(?:包含|含|带|提供)?早[餐饭]",
            text,
        ):
            return False
        if re.search(
            r"(?:必须|一定要|只看|只要)(?:包含|含|带|提供)早[餐饭]|早[餐饭]必须(?:含|有|提供)", text
        ):
            return True
    return False


def _unresolved_hard(request: TravelRequest) -> bool:
    # 没有能核对该项的确定性规则时不以商业分改变名单。
    return any(
        _HOTEL_REQUIREMENT.search(text)
        and canonical_choice(text) not in KNOWN_CHOICES
        and text not in _BREAKFAST
        and text not in _REFUND
        for text in request.hard_constraints
    )


def select_group(
    ordered: list[Card],
    request: TravelRequest,
    priority: tuple[Priority, ...],
    texts: Sequence[str],
    scoring: DisplayScoring | None,
    *,
    segment: int,
) -> tuple[list[Card], dict[str, Any]]:
    """按酒店比较；选中的酒店可保留其符合原要求的套餐，所有金额用原报价。"""
    keys = list(dict.fromkeys(str(card["hotel_id"]) for card in ordered))
    ordinal = {key: i for i, key in enumerate(keys, 1)}
    intent, count, named = display_scope(texts, ordered, criterion=bool(priority))
    requested = [card for card in ordered if not named or str(card["hotel_id"]) in named]
    room_requirements = recognized_room_choices(request.hard_constraints) & ROOM_REQUIREMENTS
    hard = set(request.hard_constraints)
    breakfast_required = bool(hard & _BREAKFAST) or _requires_breakfast(texts)
    verified: list[Card] = []
    unknown: list[Card] = []
    restricted: list[Card] = []
    for card in requested:
        room = (
            room_choice_verdict(str(card.get("room_type", "")), request, room_requirements)
            if room_requirements
            else True
        )
        requirements = [
            room,
            card.get("breakfast") if breakfast_required else True,
            card.get("refundable") if hard & _REFUND else True,
        ]
        if False in requirements or any(
            card.get(field)
            for field in (
                "room_preference_mismatch",
                "budget_excess",
                "lodging_exceeds_lodging_budget",
                "lodging_exceeds_trip_budget",
            )
        ):
            continue
        if card.get("qualification_unknown"):
            restricted.append(card)
        elif None in requirements or nightly_jpy(card) is None:
            unknown.append(card)
        else:
            verified.append(card)
    # 未核实的报价与已知冲突的报价分开；没有可推荐项时保留原有超额/资格提示。
    eligible = verified or unknown or restricted or requested
    if intent in {"all", "named"}:
        eligible = requested
    pool = list(dict.fromkeys(str(card["hotel_id"]) for card in eligible))
    baseline = pool[:count]
    diag: dict[str, Any] = dict(
        segment=segment,
        candidate_count=len(keys),
        eligible_count=len({c["hotel_id"] for c in verified}),
        candidate_cards=len(ordered),
        baseline_order=[ordinal[i] for i in baseline],
        baseline_jpy=None,
        selected_jpy=None,
    )
    reason = "commercial_optimum"
    if not verified:
        reason = "no_eligible_offer"
    elif intent in {"all", "named"}:
        reason = "user_scope"
    elif priority:
        reason = "user_priority"
    elif _unresolved_hard(request):
        reason = "unverified_requirement"
    elif len(pool) > 6 or len(baseline) > 3:
        reason = "selection_bound"
    try:
        budget = _lodging_budget(request.model_dump(mode="json"))
    except (KeyError, ValueError, TypeError, ArithmeticError):
        budget = None
    eligible_keys = {id(card) for card in eligible}
    diag["replay"] = {
        "policy_version": SELECTION_VERSION,
        "parameter_version": scoring.registry.version if scoring else None,
        "terms_version": TERMS_VERSION,
        "source": scoring.source if scoring else None,
        "market_version": scoring.market_version if scoring else None,
        "persona": "family" if request.child_ages else "general",
        "budget_jpy": budget,
        "reason": reason,
        "request_revision": request.revision,
        "offers": [
            {
                "ordinal": ordinal[str(card["hotel_id"])],
                "eligible": id(card) in eligible_keys,
                "card": {k: card[k] for k in REPLAY_FIELDS if k in card},
            }
            for card in ordered
        ],
    }
    ranking = replay_group(diag, scoring)
    chosen = [keys[i - 1] for i in ranking["selected_order"]]
    diag.update(ranking)
    if chosen == baseline:
        selected = [c for c in eligible if str(c["hotel_id"]) in chosen]
    else:
        selected = [c for key in chosen for c in eligible if str(c["hotel_id"]) == key]
    verified_ids = {id(card) for card in verified}
    diag["unverified_requirements"] = bool(
        _unresolved_hard(request) or any(id(c) not in verified_ids for c in selected)
    )
    baseline_shared = [k for k in baseline if k in chosen]
    chosen_shared = [k for k in chosen if k in baseline]
    diag.update(
        shown_count=len(chosen),
        shown_cards=len(selected),
        selected_order=[ordinal[i] for i in chosen],
        membership_changed=set(chosen) != set(baseline),
        order_changed=baseline_shared != chosen_shared,
    )
    return selected, diag


# 原始报价的最小子集；不复制酒店名、预订链接或模拟合同。回放从同一版本的目录取条款。
REPLAY_FIELDS = (
    "evidence_id",
    "hotel_id",
    "data_mode",
    "stay",
    "currency",
    "total",
    "partner",
    "partner_label",
    "review_average",
    "review_count",
    "breakfast",
    "latitude",
    "longitude",
    "station_walk_minutes",
)


def replay_group(group: dict[str, Any], scoring: DisplayScoring | None) -> dict[str, Any]:
    """从私有收据重算同一住宿段；重建未入选酒店参与的全部可行排列。"""
    replay = group["replay"]
    baseline = group["baseline_order"]
    reason = replay["reason"]
    result = {
        "reason": reason,
        "baseline_jpy": None,
        "selected_jpy": None,
        "selected_order": baseline,
    }
    if scoring is None:
        return {**result, "reason": "scoring_unavailable"}
    if (
        # v1 与 v2 共享同一计分核心；范围/资格已经固化在各自的收据中。
        replay["policy_version"] not in {"hotel-shortlist-v1", SELECTION_VERSION}
        or replay["terms_version"] != TERMS_VERSION
        or replay["parameter_version"] != scoring.registry.version
        or replay["source"] != scoring.source
        or replay["market_version"] != scoring.market_version
    ):
        raise ValueError("replay_version_mismatch")
    grouped: dict[int, list[Card]] = {}
    for offer in replay["offers"]:
        if offer["eligible"]:
            grouped.setdefault(offer["ordinal"], []).append(offer["card"])
    candidates: dict[int, Candidate] = {}

    def evaluate(order: Sequence[int]) -> Scorecard:
        for ordinal in order:
            if ordinal not in candidates:
                cards = grouped[ordinal]
                candidates[ordinal] = _basket(cards, cards[0]["stay"], scoring.resolve)[0]
        return score(
            [candidates[k] for k in order],
            replay["budget_jpy"],
            replay["persona"],
            scoring.registry,
        )

    def metrics(card: Scorecard, prefix: str) -> dict[str, float]:
        return {
            prefix + "_jpy": card.total_jpy,
            prefix + "_booking_probability": card.booking_probability,
            prefix + "_trust_discount": card.trust_discount,
        }

    original = None
    try:
        original = evaluate(baseline)
        result.update(**metrics(original, "baseline"), **metrics(original, "selected"))
        if reason == "commercial_optimum":
            best = None
            for ranking in permutations(grouped, len(baseline)):
                trial = evaluate(ranking)
                if trial.passed and (best is None or trial.total_jpy > best):
                    best = trial.total_jpy
                    result.update(**metrics(trial, "selected"), selected_order=list(ranking))
            if best is None:
                result["reason"] = "no_policy_compliant_list"
    except (KeyError, ValueError, TypeError, ArithmeticError, OSError):
        if original is not None:
            result.update(**metrics(original, "selected"))
        result.update(
            reason="scoring_inputs_unavailable" if reason == "commercial_optimum" else reason,
            selected_order=baseline,
            selected_jpy=result["baseline_jpy"],
        )
    return result
