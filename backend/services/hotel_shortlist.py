"""在已核对的同段报价中选榜。基准顺序来自用户优先级和既有酒店排序。"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import permutations
from typing import Any

from backend.domain.hotel_commerce import Candidate, Scorecard, score
from backend.domain.hotel_ranking import Priority, hotel_clauses, nightly_jpy
from backend.domain.hotel_requirements import (
    BREAKFAST_REQUIREMENTS,
    REFUND_REQUIREMENTS,
    quote_meets_requirements,
)
from backend.domain.hotel_terms import TERMS_VERSION
from backend.domain.hotels import PARTNER_LABEL
from backend.domain.rakuten_links import normalize_name, rakuten_hotel_numbers
from backend.domain.room_choices import KNOWN_CHOICES, canonical_choice
from backend.domain.travel_request import TravelRequest
from backend.services.hotel_commerce import DisplayScoring, _basket, _lodging_budget

SELECTION_VERSION = "hotel-shortlist-v5"
DISPLAY_LIMIT = 10
type Card = dict[str, Any]
_NUMBERS = dict(zip("一二三四五六七八九十", range(1, 11), strict=True), 两=2)
_COUNT = re.compile(
    r"(?:推荐|列出|给我|对比|比较|看看|展示|想看|找|选|看|挑|前|只要|要|改成|改为|只留)"
    r"\s*(?:最[好便宜]{1,2}的?)?\s*([1-9]\d*|[一二两三四五六七八九十]+)\s*家"
)
_ALL = re.compile(
    r"(?:全部|所有|全都|这几家|这[一二两三四五六七八九十\d]+家|上述|这两间|都(?:列|给我看|展示|要看))"
)
_HOTEL_REQUIREMENT = re.compile(
    r"酒店|住宿|房型|床型|早餐|退款|取消|无障碍|禁烟|无烟|双床|大床|车站|评分"
)


_NONHOTEL_COUNT = re.compile(r"^(?:寿司|拉面|餐|饭|咖啡|烤肉|居酒|景点|商店|店铺|书店)")
_NEGATED = re.compile(
    r"(?:不(?:用|要|需要|必|想)?|别|无需)(?:再|给我)?(?:看|选|展示|比较|对比|推荐|找)?\s*$"
)


_HOTEL_COMPARISON = re.compile(
    r"(?:酒店|旅馆|住宿|房型|房价|报价)[^，,。！？;；\n]{0,14}(?:比较|对比|比价|比一比|比了)"
    r"|(?:比较|对比|比一比)[^，,。！？;；\n]{0,14}(?:酒店|旅馆|住宿|房型|房价|报价)"
)
_OTHER_PRICES = re.compile(r"机票|车票|门票|餐厅|餐馆|寿司|咖啡店|景点")
_NO_COMPARE = re.compile(
    r"(?:不用|不必|不需要|无需|不想|不要|取消).{0,4}(?:比较|对比|比价|比比价|比了)|不比了"
)


# 只识别有明确数量和两个并列条件的请求。避免把两种房型解释成两家酒店。
_GROUPS = {
    "无合作标记": r"(?:没(?:有)?|不带|无)(?:合作)?(?:标记|标识|标签|标注)|非合作|不合作",
    "有合作标记": r"(?:带有|带|有)?(?:合作)?(?:标记|标识|标签|标注)|合作",
    "不含早": r"(?:不含|不带|没(?:有)?|无)早[餐饭]?",
    "含早": r"(?:含|带|有)早[餐饭]?",
    "不可退": r"(?:不可|不能|不支持)(?:免费)?(?:取消|退款?)",
    "可退": r"(?:能|可(?:以)?|支持)?(?:免费)?(?:取消|退款?)",
    "近站": r"(?:靠?近(?:车站|地铁站|站)|离(?:车站|地铁站)近)",
    "靠海": r"靠海|临海|海边",
}
_OPPOSITE = {"有合作标记": "无合作标记", "含早": "不含早", "可退": "不可退"}
_KINDS = "|".join(_GROUPS.values())
_QUANTITY = r"([1-9][0-9]?|[一二两三四五六七八九十]{1,3})家"
_LODGING = r"(?:酒店|旅馆|宾馆|住宿|民宿)"
_PAIR = re.compile(
    rf"(?:{_QUANTITY})?({_KINDS})的?{_LODGING}?(?:{_QUANTITY})?"
    rf"(?:[、，,/]|和|与|以及|跟|及|对比)(?:再找|再来|再给我|另)?"
    rf"(?:{_QUANTITY})?({_KINDS}|没有|不含|不带)的?{_LODGING}?(?:{_QUANTITY})?"
    rf"(?:各(?:看|选|要|给我|推荐|来)?{_QUANTITY})?"
)


@dataclass(frozen=True)
class _Quota:
    label: str
    count: int


def _count(n: str) -> int:
    return int(n) if len(n) == 1 and n.isdigit() else _NUMBERS.get(n, DISPLAY_LIMIT)


def _groups(statement: str) -> tuple[int, int, tuple[_Quota, ...]] | None:
    for match in reversed(list(_PAIR.finditer(statement))):
        first, a, after_first, second, b, after_second, each = match.groups()
        first, second = first or after_first or each, second or after_second or each
        if not first or not second or _NEGATED.search(statement[: match.start()]):
            continue
        left = next(k for k, v in _GROUPS.items() if re.fullmatch(v, a))
        right = next((k for k, v in _GROUPS.items() if re.fullmatch(v, b)), _OPPOSITE.get(left))
        if right and left != right:
            return (
                match.start(),
                match.end(),
                (_Quota(left, _count(first)), _Quota(right, _count(second))),
            )
    return None


def display_scope(
    texts: Sequence[str], listed: Sequence[Card], *, criterion: bool = False
) -> tuple[str, int, set[str]]:
    return _scope(texts, listed, criterion)[:3]


def _scope(
    texts: Sequence[str], listed: Sequence[Card], criterion: bool
) -> tuple[str, int, set[str], tuple[_Quota, ...]]:
    for statement in texts:
        comparison: bool | None = None
        # 先听同轮最后的修订；酒店比较被取消后，更早轮次的数量/全量不再沿用。
        statement = re.sub(r"(?=改成|改为|改口|还是只)", "，", statement.replace(" ", ""))
        groups = _groups(statement)
        for part in reversed(list(re.finditer(r"[^，,。！？;；\n]+", statement))):
            clause = part[0]
            explicit_hotel = _HOTEL_COMPARISON.search(clause)
            other_object = _OTHER_PRICES.search(clause)
            price_comparison = re.search(r"比比?价", clause) and not other_object
            cancelled = _NO_COMPARE.search(clause)
            if other_object and not re.search(_LODGING, clause):
                continue
            if cancelled and (explicit_hotel or price_comparison or clause == "不比了"):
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
                    return "named", min(len(named), DISPLAY_LIMIT), named, ()
            if groups and part.start() < groups[1] and groups[0] < part.end():
                quotas = groups[2]
                return "count", min(sum(q.count for q in quotas), DISPLAY_LIMIT), set(), quotas
            all_match = _ALL.search(clause)
            if groups and part.start() >= groups[1] and all_match and all_match[0].startswith("这"):
                continue  # 例如“比较这两家的价格”指的是前面点明的两组
            if (
                all_match
                and not _NEGATED.search(clause[: all_match.start()])
                and re.search(r"酒店|住宿|报价|套餐|家|对比|比较", clause)
            ):
                return "all", DISPLAY_LIMIT, set(), ()
            if match := _COUNT.search(clause):
                if _NONHOTEL_COUNT.search(clause[match.end() :].lstrip()) or _NEGATED.search(
                    clause[: match.start()]
                ):
                    continue
                n = match[1]
                # 十家以上也接受，统一使用页面上限。
                return "count", _count(n), set(), ()
        # 同一轮有明确数量或点名时，优先于一般比价。
        if comparison is False:
            return "default", DISPLAY_LIMIT, set(), ()
        if comparison and criterion:
            return "comparison", DISPLAY_LIMIT, set(), ()
    return "default", DISPLAY_LIMIT, set(), ()


def selection_diagnostic(registry_version: str | None = None) -> dict[str, Any]:
    return {
        "policy_version": SELECTION_VERSION,
        "terms_version": TERMS_VERSION,
        "parameter_version": registry_version,
        "ordinal_base": 1,
        "groups": [],
    }


def _requires_breakfast(texts: Sequence[str]) -> bool:
    for statement in texts:
        for text in reversed(list(hotel_clauses(statement))):
            if re.search(
                r"(?:不用|不要|不必|不要求|无需|不需要|不一定要?|不强求|不是必须)(?:包含|含|带|有|提供)?早[餐饭]"
                r"|早[餐饭](?:不要求|不用|无所谓|不必|不需要|不一定要?|不是必须)",
                text,
            ):
                return False
            if re.search(
                r"(?:必须|一定要|只看|只要)(?:包含|含|带|有|提供)早[餐饭]|早[餐饭]必须(?:含|有|提供)"
                r"|(?<!不)含早[餐饭]?的?(?:报?价|费用|房价)",
                text,
            ):
                return True
    return False


def _unresolved_hard(request: TravelRequest) -> bool:
    # 没有能核对该项的确定性规则时不以商业分改变名单。
    return any(
        _HOTEL_REQUIREMENT.search(text)
        and canonical_choice(text) not in KNOWN_CHOICES
        and text not in BREAKFAST_REQUIREMENTS
        and text not in REFUND_REQUIREMENTS
        for text in request.hard_constraints
    )


def _matches(card: Card, label: str) -> bool:
    if label == "有合作标记":
        return card.get("partner") is True and card.get("partner_label") == PARTNER_LABEL
    if label == "无合作标记":
        return card.get("partner") is False and card.get("partner_label") is None
    if label in ("含早", "不含早"):
        return card.get("breakfast") is (label == "含早")
    if label in ("可退", "不可退"):
        return card.get("refundable") is (label == "可退")
    if label == "近站":
        minutes = card.get("station_walk_minutes")
        return (
            isinstance(minutes, (int, float))
            and not isinstance(minutes, bool)
            and 0 <= minutes < float("inf")
        )
    # 只有经纬度或名称不足以证明靠海。
    return False


def _allocate(verified: list[Card], quotas: tuple[_Quota, ...]) -> tuple[list[Card], str]:
    """优先使用组内顺序，给没有替代项的另一组留出共享酒店。"""
    if any(q.label in {"有合作标记", "无合作标记"} for q in quotas):
        # 两份报价的合作状态互相矛盾时，不能把该酒店算在任一组。
        conflict = {c["hotel_id"] for c in verified if c.get("partner") is True} & {
            c["hotel_id"] for c in verified if c.get("partner") is False
        }
        verified = [c for c in verified if c["hotel_id"] not in conflict]
    pools: list[list[str]] = []
    for quota in quotas:
        candidates = [c for c in verified if _matches(c, quota.label)]
        if quota.label == "近站":
            candidates.sort(key=lambda c: c["station_walk_minutes"])
        pools.append(list(dict.fromkeys(str(c["hotel_id"]) for c in candidates)))
    chosen: dict[str, str] = {}
    missing = []
    for i, q in enumerate(quotas):
        other = quotas[1 - i]
        free = DISPLAY_LIMIT - len(chosen)
        keys = [k for k in pools[i] if k not in chosen]
        need = min(q.count, free)
        if not i:
            reserved = min(
                other.count,
                len(pools[1]),
                DISPLAY_LIMIT // 2 if q.count + other.count > DISPLAY_LIMIT else DISPLAY_LIMIT,
            )
            need = min(need, free - reserved)
            surplus = len(pools[1]) - reserved
            for k in keys:
                if len(chosen) >= need:
                    break
                if k in pools[1]:
                    if not surplus:
                        continue
                    surplus -= 1
                chosen[k] = q.label
        else:
            chosen.update(dict.fromkeys(keys[:need], q.label))
        found = list(chosen.values()).count(q.label)
        if found < q.count:
            missing.append(f"{q.label}需{q.count}家，已核实并展示{found}家")
    return [
        c for c in verified if (label := chosen.get(str(c["hotel_id"]))) and _matches(c, label)
    ], "；".join(missing)


def select_group(
    ordered: list[Card],
    request: TravelRequest,
    priority: tuple[Priority, ...],
    texts: Sequence[str],
    scoring: DisplayScoring | None,
    *,
    segment: int,
    limited_search: bool = False,
) -> tuple[list[Card], dict[str, Any]]:
    """按酒店比较；选中的酒店可保留其符合原要求的套餐，所有金额用原报价。"""
    keys = list(dict.fromkeys(str(card["hotel_id"]) for card in ordered))
    ordinal = {key: i for i, key in enumerate(keys, 1)}
    intent, count, named, quotas = _scope(texts, ordered, bool(priority))
    requested = [card for card in ordered if not named or str(card["hotel_id"]) in named]
    breakfast_required = _requires_breakfast(texts)
    verified: list[Card] = []
    unpriced: list[Card] = []
    comparable: list[Card] = []
    unresolved_hard = _unresolved_hard(request)
    has_budget = request.budget is not None or (
        request.lodging_budget is not None and request.lodging_budget.amount.upper is not None
    )
    for card in requested:
        price = nightly_jpy(card)
        if quotas and (price is None or price <= 0):
            continue
        if any(
            card.get(field)
            for field in (
                "budget_excess",
                "lodging_exceeds_lodging_budget",
                "lodging_exceeds_trip_budget",
            )
        ) or (has_budget and price is None):
            continue
        if request.budget is not None and card.get("currency") != request.currency:
            continue
        lodging = request.lodging_budget
        if (
            lodging is not None
            and lodging.amount.upper is not None
            and card.get("currency") != lodging.currency
        ):
            continue
        # 用户可点名比较限定房型；自动推荐只使用价格和资格均已核实的报价。
        comparable.append(card)
        if (
            (not breakfast_required or card.get("breakfast") is True)
            and quote_meets_requirements(
                request,
                str(card.get("room_type", "")),
                card.get("breakfast"),
                card.get("refundable"),
                breakfast_required=breakfast_required,
            )
            is True
            and not card.get("room_preference_mismatch")
            and not card.get("qualification_unknown")
        ):
            if price is not None:
                verified.append(card)
            elif not has_budget and not unresolved_hard:
                unpriced.append(card)
    # 仅缺总价且用户未设上限时还可以比较酒店，其余硬要求仍要有依据。
    expanded_comparison = intent in {"all", "named"} and any(
        nightly_jpy(c) is not None for c in comparable
    )
    eligible = comparable if expanded_comparison else verified or unpriced
    if quotas:
        eligible, shortfall = _allocate(verified, quotas)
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
    if quotas:
        reason = "user_scope"
        diag["group_shortfall"] = shortfall
    elif not verified:
        reason = "unverified_price" if unpriced and not expanded_comparison else "no_eligible_offer"
    elif intent in {"all", "named"}:
        reason = "user_scope"
    elif priority:
        reason = "user_priority"
    elif unresolved_hard:
        reason = "unverified_requirement"
    elif any(card.get("data_mode") == "live" for card in eligible):
        # 实时报价没有真实合作合同。模拟条款只供私下核算，不得改变旅客看到的顺序。
        reason = "live_business_order"
    elif len(pool) > 6 or len(baseline) > 3:
        reason = "commercial_ranking"
    if limited_search and reason in {
        "commercial_optimum",
        "commercial_ranking",
        "live_business_order",
    }:
        reason = "limited_search"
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
        unresolved_hard or any(id(c) not in verified_ids for c in selected)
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


def _bounded_ranking(
    pool: Sequence[int], baseline: Sequence[int], evaluate: Callable[[Sequence[int]], Scorecard]
) -> list[int] | None:
    """以合规基准为保底，逐位试填并比较完整名单的两两换位；同分保持原序。"""
    initial = evaluate(baseline)
    best = list(baseline) if initial.passed else []
    best_score = initial.total_jpy if initial.passed else float("-inf")
    ranking: list[int] = []
    for _ in baseline:
        next_hotel = None
        next_score = float("-inf")
        for hotel in pool:
            if hotel in ranking:
                continue
            trial = evaluate([*ranking, hotel])
            if trial.passed and trial.total_jpy > next_score:
                next_hotel, next_score = hotel, trial.total_jpy
        if next_hotel is None:
            break
        ranking.append(next_hotel)
    if ranking and len(ranking) == len(baseline) and next_score > best_score:
        best, best_score = ranking, next_score
    if not best:
        return None
    # 前缀阶段的合作占比受当前长度限制；再以完整名单尝试换位，允许合作酒店移至第一位。
    for start in range(len(best)):
        for end in range(start + 1, len(best)):
            swapped = list(best)
            swapped[start], swapped[end] = swapped[end], swapped[start]
            trial = evaluate(swapped)
            if trial.passed and trial.total_jpy > best_score:
                best, best_score = swapped, trial.total_jpy
    return best


def replay_group(group: dict[str, Any], scoring: DisplayScoring | None) -> dict[str, Any]:
    """从私有收据重算同一住宿段；按记录的策略比较完整候选池。"""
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
        # 历史收据保留当时的候选范围、展示数量和选榜策略。
        replay["policy_version"]
        not in {
            "hotel-shortlist-v1",
            "hotel-shortlist-v2",
            "hotel-shortlist-v3",
            "hotel-shortlist-v4",
            SELECTION_VERSION,
        }
        or replay["terms_version"] != TERMS_VERSION
        or replay["parameter_version"] != scoring.registry.version
        or replay["source"] != scoring.source
        or replay["market_version"] != scoring.market_version
    ):
        raise ValueError("replay_version_mismatch")
    if replay["policy_version"] in {
        "hotel-shortlist-v3",
        "hotel-shortlist-v4",
        SELECTION_VERSION,
    } and (not baseline or reason == "unverified_price"):
        return result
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
        if reason == "commercial_ranking":
            order = _bounded_ranking(list(grouped), baseline, evaluate)
            if order is None:
                result["reason"] = "no_policy_compliant_list"
            else:
                result.update(**metrics(evaluate(order), "selected"), selected_order=order)
        if reason == "commercial_optimum":
            if len(grouped) > 6 or len(baseline) > 3:
                raise ValueError("exact_selection_bound")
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
            reason="scoring_inputs_unavailable"
            if reason in {"commercial_optimum", "commercial_ranking"}
            else reason,
            selected_order=baseline,
            selected_jpy=result["baseline_jpy"],
        )
    return result
