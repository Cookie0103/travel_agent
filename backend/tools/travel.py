"""旅行工具的固定注册表与执行边界；SDK负责选工具，这里只验证和调用业务服务。"""

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.exc import SQLAlchemyError

from backend.adapters.external_api import CALL_OBSERVATIONS, REQUEST_DEADLINE
from backend.adapters.live_data import LiveData
from backend.adapters.open_meteo import city_forecast
from backend.domain.booking import HoldHotelInput
from backend.domain.choices import ChoiceKind, FormInput
from backend.domain.commitments import register
from backend.domain.condition_labels import update_message
from backend.domain.conversation import ConversationStateInput
from backend.domain.draft_feedback import feedback_facts, with_hints
from backend.domain.execution import RunContext, ToolReason
from backend.domain.external_data import (
    ExternalAttempt,
    ExternalDataError,
    external_code,
    supplier_refusal,
)
from backend.domain.hotel_details import HotelDisplayDetails
from backend.domain.hotel_selection import HOTEL_CANDIDATE_LIMIT
from backend.domain.itinerary import ItineraryProposal, RouteInput, ValidationReport
from backend.domain.opening_hours import TOKYO
from backend.domain.plans import InitialStage, PlanDraft, StageInput
from backend.domain.room_choices import room_choices_view
from backend.domain.tool_facts import EvaluationSkillName, SkillName, SkillUse
from backend.domain.travel_request import (
    HOTEL_FIELD_LABELS,
    ConversationRequestPatch,
    lodging_budget_relation,
)
from backend.domain.visit_clause import recover_clause
from backend.domain.visit_policy import recover as recover_visits
from backend.services import decision_archive
from backend.services.bookings import BookingService
from backend.services.catalog import CatalogResult, CatalogService
from backend.services.choices import ChoiceService
from backend.services.common import ServiceError
from backend.services.draft_feedback import STATE_TOOLS, observe_feedback
from backend.services.hotel_selection import HotelSelectionService
from backend.services.hotels import HotelService, cards
from backend.services.planning import PlanningService, ValidatedProposal
from backend.services.plans import PlanInput, PlanService
from backend.services.travel import TravelService, require_revision
from backend.tools import hotel_followup, intake
from backend.tools.contracts import (
    CONCURRENT_READS,
    PRESENTATION_RESULT_LIMIT,
    RESULT_LIMIT,
    WRITE_KINDS,
    ToolDefinition,
    ToolResult,
    committed_confirmation,
    validation_paths,
    with_repair_rounds,
)
from backend.tools.dispatch import PENDING
from backend.tools.edit_recovery import RECOVERABLE, repair_edit
from backend.tools.execution import AUTO_PRESENTATION
from backend.tools.fencing import fence
from backend.tools.grounding import (
    conflicting_range,
    grounded_fields,
    guard_child_ages,
    reconcile_pace,
    reconcile_visits,
)
from backend.tools.lookup_program import LookupGate
from backend.tools.party_clause import partial_group, party_statement
from backend.tools.party_clause import recover_clause as recover_party_clause
from backend.tools.party_recovery import recover_party
from backend.tools.region_wiki import RegionSearchInput, region_result
from backend.tools.search import DEFINITIONS as SEARCH_DEFINITIONS
from backend.tools.search import ContentSearchInput, PlaceSearchInput, place_suggestions
from backend.tools.skill_config import SkillConfig
from backend.trace_log import trace


class EntityInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entity_id: str = Field(
        min_length=1,
        max_length=100,
        description="搜索返回的place_id或article_id；不是evidence_id。证据UUID仅用于行程/路线引用。",
    )


SKILL_TOPICS: dict[SkillName, str] = {
    "hotel-comparison": "解释已展示酒店差异",
    "itinerary-revision": "只改指定活动或时段",
    "multi-city": "跨城分段和转场",
    "budget-relaxation": "无房或预算放宽卡",
    "external-errors": "供应商失败或重试",
    "repair-limit": "修复额度耗尽",
    "trip-intake": "登记需求与确认卡",
    "day-planning": "分天安排活动和时段",
    "preference-memory": "本次及长期偏好",
    "place-selection": "筛选景点候选",
    "route-estimation": "核对相邻活动交通",
    "weather-planning": "户外活动与雨天备选",
    "hotel-pick": "站内选酒店或跳过",
    "ota-handoff": "乐天外链与站外选宿",
    "budget-scope": "区分全程与住宿预算",
    "hotel-room-plans": "比较同店房型和套餐",
    "draft-review": "解释草稿校验与修复",
    "draft-resume": "恢复中断的行程展示",
    "content-reading": "查攻略并引用原文",
    "booking-hold": "模拟暂留与用户确认",
}


class SkillInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: SkillName


class EvaluationSkillInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: EvaluationSkillName


class HotelSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    expected_revision: int = Field(strict=True, ge=0)
    hotel_id: str | None = Field(default=None, min_length=1, max_length=100)
    segment_arrive: date | None = Field(
        default=None,
        description="多城市时必填：所查住宿段的arrive日期；单城市省略。不修改全局旅行条件。",
    )
    preview_night: date | None = Field(
        default=None,
        description="仅当用户明确只查某一晚时填该晚入住日期，须在当前段内。仅限本段目的地区域，不能指定hotel_id。只读参考价，不展示、不选房、不确认可订。整段查询省略。",
    )
    limit: int = Field(
        default=HOTEL_CANDIDATE_LIMIT,
        strict=True,
        ge=1,
        le=HOTEL_CANDIDATE_LIMIT,
        description="普通推荐省略，本段查询完整候选池；显式小值用于小范围比较。指定hotel_id可查同店套餐。",
    )


@dataclass(frozen=True)
class HotelCandidatePool:
    quotes: dict[UUID, UUID]  # offer_id -> evidence_id，二者均可用于重展
    full_search: bool


class SelectHotelInput(BaseModel):
    """入参只有条件版本：酒店身份(乐天链接/已展示候选名)由服务端从本轮可信用户原话解析，模型不能提供。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    expected_revision: int = Field(strict=True, ge=0)


class WeatherInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    expected_revision: int = Field(strict=True, ge=0)


class RefreshOfferInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    expected_revision: int = Field(strict=True, ge=0)
    offer_id: UUID


class PresentationInput(BaseModel):
    """普通酒店比较填component=hotel_comparison、expected_revision，省略offer_ids以使用本轮各住宿段完整候选；重展已有报价或比较指定套餐可传offer_ids。行程只填component=itinerary和stage返回的draft_id。选择卡填component=choice、kind和expected_revision。酒店比较与行程两类参数不得混填，选择卡同样不能混用其他组件参数。offer_ids填卡片的offer_id；行程的hotel_evidence_id填卡片的evidence_id。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    component: Literal["hotel_comparison", "itinerary", "choice"]
    expected_revision: int | None = Field(default=None, strict=True, ge=0)
    offer_ids: tuple[UUID, ...] = Field(default=(), max_length=6 * HOTEL_CANDIDATE_LIMIT)
    draft_id: UUID | None = None
    kind: ChoiceKind | None = None

    @model_validator(mode="after")
    def valid_component(self) -> "PresentationInput":
        if len(self.offer_ids) != len(set(self.offer_ids)):
            raise ValueError("报价ID不能重复")
        if self.component == "choice":
            if (
                self.kind is None
                or self.expected_revision is None
                or self.offer_ids
                or self.draft_id
            ):
                raise ValueError("选择卡仅需要kind与条件版本，选项由服务端生成")
            return self
        if self.kind is not None:
            raise ValueError("其他展示不能带选择类型")
        if self.component == "hotel_comparison":
            if self.expected_revision is None or self.draft_id is not None:
                raise ValueError("酒店卡片需要条件版本；只在指定已有报价时传offer_ids")
        elif self.draft_id is None or self.offer_ids or self.expected_revision is not None:
            raise ValueError("行程卡片仅需要草稿ID")
        return self


DEFINITIONS = (
    *SEARCH_DEFINITIONS,
    ToolDefinition(
        "get_weather_forecast",
        "按当前行程各城市段查询每日天气。覆盖范围以日本当地当天起16天为限；缺失日期保持未知。",
        WeatherInput.model_json_schema(),
    ),
    ToolDefinition(
        "get_article",
        "按search_content返回的article_id读取原文和来源；不能传evidence_id。",
        EntityInput.model_json_schema(),
    ),
    ToolDefinition(
        "get_place_facts",
        "按search_places返回的place_id读取属性；不能传evidence_id；缺字段保持未知。",
        EntityInput.model_json_schema(),
    ),
    ToolDefinition(
        "update_travel_request",
        "只记录用户明确表达的条件；set/clear，必须检查expected_revision。"
        "全程budget与lodging_budget原值同时保留，不换汇、拆分或猜房晚。"
        "完整行程有住宿且missing_fields含lodging_budget才问每间房每晚日元上限；0晚或单独比价不主动追问。"
        "填金额用basis=per_room_night、currency=JPY并清除lodging_budget_unlimited；明确不限写true并清除金额，null不代表不限。"
        "只有明确的每日开始时间写departure_time。抵达或返程写日期、时刻及航班/车次角色到hard_constraints；"
        "仅改航班时保留每日开始值。明确纠正旧误填时clear departure_time并列入explicit_fields。"
        "每轮提取用户说出的目的地/日期/同行者/房间/两预算/节奏，不要求先填右侧。"
        "手填值优先；明确改成新值的字段列入explicit_fields，模糊提取不要列入。"
        "回执skipped_fields未更新，必须追问；实际更新向用户告知回执message。"
        "房型优先用room_preferences严格枚举：lodging=private/dorm/capsule/any，smoking=nonsmoking/any，bed=twin/double/any；无要求用any，未提项省略。"
        "hard_constraints保留未提项，只替换本次房型组；明确删除用remove_hard_constraints列出当前旧文本，并声明explicit_fields=hard_constraints。"
        "房型组只有用户明确更改才写；短答“都可以”仅对应当前组。"
        "原有同组值由服务端替换，保留未提及的房型、其他硬条件及手填值。"
        "查询或刷新前missing_fields含hotel_search_location时，只追问具体住宿地点或城市。"
        "set.hotel_search_location记录地点且保留city，机场起终点不能充作住宿地点；不重复询问已知字段。"
        "返回预算冲突时先追问以哪个为准，回答后只改用户指定字段，不比较酒店。",
        ConversationRequestPatch.model_json_schema(),
        kind="state",
    ),
    ToolDefinition(
        "update_conversation_state",
        "记录用户明确授权的酒店比较/完整行程目标(goals)，后续澄清不重设goals。追问前记录唯一awaiting_field；只能问服务端missing_fields。用户取消用cancel。不能自报完成；实际查询展示后服务端自动推进。元数据不增旅行revision。核心条件齐全且仍有未定的出行信息/酒店偏好时，服务端自动展示一张合并选择卡(结果含choice或awaiting_trip_details)，你只提示用户在卡片里确认，不在文字里问卡片覆盖的内容。",
        ConversationStateInput.model_json_schema(),
        kind="state",
    ),
    ToolDefinition(
        "load_skill",
        "按当前任务选一项，返回操作说明。工具权限不变。\n"
        + "\n".join(f"{name}：{topic}" for name, topic in SKILL_TOPICS.items()),
        SkillInput.model_json_schema(),
    ),
    ToolDefinition(
        "search_hotel_offers",
        "按当前入住条件查询一段住宿的候选，普通推荐省略limit。实时模式逐晚核算乐天含税报价，各酒店取一份报价，指定hotel_id时查该店套餐。各段查询后调用展示工具，由服务端从完整候选中选至多10家；价格未知不猜测。offer_id用于刷新或重展，evidence_id用于行程hotel_evidence_id。多城市必须带segment_arrive=段到达日期，各段报价用于hotel_stays；不修改全局city/日期，单城市可省略。"
        "用户明确只查某晚时用preview_night，仅回复单晚参考价，不调用展示或选房工具，不承诺可订。",
        HotelSearchInput.model_json_schema(),
    ),
    ToolDefinition(
        "select_hotel_from_chat",
        "用户在聊天里用乐天链接和/或已展示酒店的名字选酒店(“就住这个”)时调用；入参只有expected_revision，"
        "服务端只从本轮用户原话解析酒店，你不能指定酒店、城市或价格，也不能用它替用户做选择。"
        "返回status：selected(已按相同服务端校验记录该住宿段，看all_selected/remaining_segments)；"
        "needs_confirmation(多城市未说城市，已发归段确认卡或填城市卡，等待用户点击)；"
        "need_link(名字对不上已展示候选，请用户贴乐天链接)；not_found(这些日期查不到该酒店)；"
        "ambiguous(列出candidates请用户指明是哪一家)；selected但remaining_segments非空只提示剩余住宿段并等待；"
        "search_failed；nothing_to_select。",
        SelectHotelInput.model_json_schema(),
        kind="state",
    ),
    ToolDefinition(
        "refresh_hotel_offer",
        "为本会话查到过的报价按当前条件重新报价；不沿用旧价格。",
        RefreshOfferInput.model_json_schema(),
    ),
    ToolDefinition(
        "estimate_routes",
        (
            "按当前交通方式查询自制路段估算；起终点用当前place证据ID，未覆盖保持unknown。"
            "先定好各项时间，再按行程顺序逐段估算（每次最多6段），每段departure取前一项结束时间，"
            "须介于前一项结束与后一项开始之间；每天首项不接路段，不要给它route_evidence_id；"
            "调整顺序或时间后，对受影响的相邻项重新估算。"
        ),
        RouteInput.model_json_schema(),
    ),
    ToolDefinition(
        "validate_itinerary",
        "检查引用证据的行程；冲突需修正，未知保留警告。首次校验后最多修复3轮，不能改写报告。",
        ItineraryProposal.model_json_schema(),
    ),
    ToolDefinition(
        "stage_plan_change",
        "新行程用initial，正式行程用patch。未确认初稿单项换点、删点、补餐用draft_edit，传原draft_id、expected_revision与一个operation，重算相邻路线。返回差异与校验，不保存正式版本，不接受锁定项改动。"
        "初稿按每日可用时段排：首日从已确认抵达起，末日结束在车站或机场，"
        "从返程时间为交通和办理手续留缓冲，飞机至少2小时。抵达/离开时间不确定按全天安排，注明假设且不写入hard_constraints，"
        "保留已明确的出行方式。只改一处的请求用稳定item_id并保留其他时段。",
        StageInput.model_json_schema(),
        kind="draft",
    ),
    ToolDefinition(
        "get_saved_plan",
        "读取本会话正式行程；默认详细卡片截短，修改后面的项目用items_only=true读取紧凑item_id/日期/名称（每页40项），按next_item_offset继续。历史证据需刷新，不能当当前事实。",
        PlanInput.model_json_schema(),
    ),
    ToolDefinition(
        "hold_hotel",
        "暂留本人本会话查询到的有效完整模拟报价；重复同一报价返回已有预订状态，不创建第二条。"
        "返回预订ID与到期时间，不能下单，用户必须在页面确认。",
        HoldHotelInput.model_json_schema(),
        kind="state",
    ),
    ToolDefinition(
        "present_travel_result",
        (PresentationInput.__doc__ or "")
        + "按本会话报价或草稿ID补卡；行程展示前重新校验，不接受模型提供事实或校验结果。",
        PresentationInput.model_json_schema(),
        kind="presentation",
        max_result_chars=PRESENTATION_RESULT_LIMIT,
    ),
    ToolDefinition(
        "present_form",
        "向用户一次问1至4个封闭选择题（key、label、multi、required、2至6个options），"
        "用户答完所有必填题后统一提交。key=transport(交通)与pace(节奏)的选项由服务端固定，"
        "你给的选项会被替换，答案写入对应类型字段；其他题的答案只以“题目：选项”写入约束文本。"
        "已有抵达/离开时间时服务端自动追加时间确认题。提问后等待用户提交，不提前规划。出行信息(节奏/起床/晚上结束/到达离开时间/同行/交通)与酒店偏好(住宿类型/禁烟/床型)由服务端合并选择卡负责，不要用本工具问这些。",
        FormInput.model_json_schema(),
        kind="presentation",
    ),
)
SCHEMAS: dict[str, type[BaseModel]] = {
    "get_weather_forecast": WeatherInput,
    "search_places": PlaceSearchInput,
    "search_region_cities": RegionSearchInput,
    "search_content": ContentSearchInput,
    "get_article": EntityInput,
    "get_place_facts": EntityInput,
    "update_travel_request": ConversationRequestPatch,
    "update_conversation_state": ConversationStateInput,
    "load_skill": SkillInput,
    "search_hotel_offers": HotelSearchInput,
    "select_hotel_from_chat": SelectHotelInput,
    "refresh_hotel_offer": RefreshOfferInput,
    "present_travel_result": PresentationInput,
    "present_form": FormInput,
    "estimate_routes": RouteInput,
    "validate_itinerary": ItineraryProposal,
    "stage_plan_change": StageInput,
    "get_saved_plan": PlanInput,
    "hold_hotel": HoldHotelInput,
}


LIVE_TOOL_TIMEOUT = 75


def repair_definitions(
    definitions: tuple[ToolDefinition, ...], max_validations: int | None
) -> tuple[ToolDefinition, ...]:
    """模型可见的修复轮数随档位；DEFINITIONS本身(基准/指纹)不变。"""
    return tuple(
        replace(d, description=with_repair_rounds(d.description, max_validations))
        if d.name == "validate_itinerary"
        else d
        for d in definitions
    )


def skill_definitions(
    definitions: tuple[ToolDefinition, ...], skills: SkillConfig
) -> tuple[ToolDefinition, ...]:
    if skills.stay_window:
        from backend.tools.stay_window import DEFINITION, EVIDENCE_DEFINITION

        definition = EVIDENCE_DEFINITION if skills.evidence_preview else DEFINITION
        if skills.evidence_preview == "delta":
            from backend.tools.stay_delta import DELTA_DEFINITION

            definition = DELTA_DEFINITION
        definitions = (*definitions, definition)
    if skills.allow_turn_pause:
        definitions = (
            *definitions,
            ToolDefinition(
                "pause_for_consultation",
                "仅咨询时或完成本轮唯一的条件更新后，可暂停剩余待办。"
                "quote 逐字引用要求暂停后续操作的本轮原话。"
                if skills.pause_after_update
                else "仅当本轮只咨询时暂缓历史待办，限本轮。"
                "quote 是用户要求暂停或仅作说明的连续原话。"
                "不得用它代替执行用户明确要求的工作。",
                {
                    "type": "object",
                    "properties": {"quote": {"type": "string", "minLength": 2, "maxLength": 60}},
                    "required": ["quote"],
                    "additionalProperties": False,
                },
            ),
        )
    if skills.placement == "all_inline":
        return tuple(d for d in definitions if d.name != "load_skill")
    names = skills.candidate_names()
    if not names:
        return definitions
    schema = SkillInput.model_json_schema()
    schema["properties"]["name"]["enum"].extend(names)
    return tuple(
        replace(definition, schema=schema) if definition.name == "load_skill" else definition
        for definition in definitions
    )


def live_definitions(definitions: tuple[ToolDefinition, ...]) -> tuple[ToolDefinition, ...]:
    return tuple(
        replace(definition, timeout_seconds=LIVE_TOOL_TIMEOUT)
        if definition.name
        in {
            "search_hotel_offers",
            "select_hotel_from_chat",
            "refresh_hotel_offer",
            "estimate_routes",
            "present_travel_result",
            "stage_plan_change",
            "validate_itinerary",
            "get_saved_plan",
            "search_places",
            "get_place_facts",
            "get_weather_forecast",
        }
        else definition
        for definition in definitions
        if definition.name != "hold_hotel"
    )


def report_detail(report: ValidationReport) -> tuple[str, ...]:
    """校验报告 -> 状态、各状态计数、未通过检查的code:status(不含名称/文案)。"""
    counts = {
        s: sum(c.status == s for c in report.checks) for s in ("verified", "unknown", "conflict")
    }
    worst = sorted(
        (c for c in report.checks if c.status != "verified"),
        key=lambda c: c.status != "conflict",
    )
    return (
        f"report:{report.status}",
        "counts:" + "/".join(f"{k[0]}{v}" for k, v in counts.items()),
        *(c.trace_label for c in worst[:5]),
    )


def conflict_count(report: ValidationReport) -> int:
    return sum(c.status == "conflict" for c in report.checks)


def call_key(name: str, arguments: dict[str, object]) -> tuple[str, str]:
    return name, json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)


def call_scope(name: str, arguments: dict[str, object]) -> tuple[str, str, str]:
    """整段和各个单晚分别保留一次修正机会。"""
    if name == "search_hotel_offers" and arguments.get("preview_night") is not None:
        name += ":preview:" + str(arguments["preview_night"])
    return (
        name,
        str(arguments.get("expected_revision", "")),
        str(arguments.get("segment_arrive", "")),
    )


MAX_VALIDATIONS_CAP = 50  # 有限实验配置的构造上限；人工档用None


def external_skill_signal(attempt: ExternalAttempt) -> bool:
    return (
        attempt.kind not in {None, "not_found_empty"} or attempt.attempts > 1 or attempt.provisional
    )


def within_result_limit(definition: ToolDefinition, result: ToolResult) -> bool:
    limit = definition.max_result_chars
    segments = result.data.get("segments")
    if definition.name == "present_travel_result" and isinstance(segments, list) and segments:
        limit *= len(segments)
    return len(json.dumps(result.model_payload(), ensure_ascii=False, default=str)) <= limit


def signalled_skills(name: str, result: ToolResult) -> tuple[SkillName, ...]:
    available: list[SkillName] = []
    if name == "update_conversation_state" and result.code is None:
        card = result.data.get("trip_ask_card")
        ready = result.data.get("ready_tasks")
        if card in ("issued", "pending"):
            available.append("trip-intake")
        elif card == "none" and isinstance(ready, list) and "itinerary" in ready:
            available.append("day-planning")
    if name == "stage_plan_change" and result.code is None and result.data.get("memory_choices"):
        available.append("preference-memory")
    if name == "present_travel_result" and result.code is None:
        if result.data.get("component") == "hotel_comparison" and result.data.get("cards"):
            available.append("hotel-comparison")
    if name == "stage_plan_change" and result.code is None:
        report = result.data.get("validation")
        if isinstance(report, dict) and report.get("status") in ("partial", "conflict"):
            available.append("draft-review")
    if result.segmented:
        available.append("multi-city")
    diagnosis = result.data.get("relaxation")
    if name == "search_hotel_offers" and (
        result.data.get("choice_card") in {"shown", "declined"}
        or isinstance(diagnosis, dict)
        and (
            result.empty
            or diagnosis.get("tier") is not None
            or bool(diagnosis.get("steps"))
            or diagnosis.get("skipped") is not None
        )
    ):
        available.append("budget-relaxation")
    if result.external_skill_needed or (
        result.external is not None and external_skill_signal(result.external)
    ):
        available.append("external-errors")
    if "repair_limit" in result.detail:
        available.append("repair-limit")
    return tuple(available)


def hotel_search_facts(result: ToolResult, name: str) -> ToolResult:
    """工具事实由实际卡与HTTP观察决定；模型不能据诊断tier猜卡或累计重试。"""
    if name != "search_hotel_offers":
        return result
    relaxation = result.data.get("relaxation")
    state = (
        "declined"
        if isinstance(relaxation, dict) and relaxation.get("declined") is True
        else "shown"
        if isinstance(result.data.get("choice"), dict)
        else "none"
    )
    return replace(
        result,
        data={
            **result.data,
            "choice_card": state,
            "attempts": result.external.attempts if result.external else 0,
            "auto_retried": bool(result.external and result.external.attempts > 1),
        },
    )


class TravelToolExecutor:
    def __init__(
        self,
        travel: TravelService,
        *,
        live: LiveData | None = None,
        max_calls: int | None = 16,
        max_validations: int | None = 4,
    ) -> None:
        if max_validations is not None and (
            type(max_validations) is not int or not 1 <= max_validations <= MAX_VALIDATIONS_CAP
        ):
            raise ValueError("校验次数只允许1(单因素首次)到档位上限")
        if live is not None:
            travel.live = live
        self.invocations = self.serial_position = 0
        self.intent_repairs = 0
        self.issue_after_success = False
        self.fresh_request: tuple[RunContext, int] | None = None
        self.stay_guard: RunContext | None = None
        self.travel, self.catalog = travel, CatalogService(travel)
        self.hotels = HotelService(travel)
        # 执行器只服务一个RunContext；重搜覆盖同一版本、住宿段的候选。
        self.hotel_candidates: dict[tuple[int, date], HotelCandidatePool] = {}
        self.planning = PlanningService(travel)
        self.plans = PlanService(travel)
        self.bookings = BookingService(travel)
        self.calls, self.max_calls = 0, max_calls
        self.rejected: dict[
            tuple[str, str], tuple[str, ...]
        ] = {}  # 自上次成功以来被blocked的(工具, 规范参数)
        self.validations = 0
        self.max_validations = max_validations
        self.last_validation: ItineraryProposal | None = None
        # 冲突最少的已校验候选；修复次数用完或暂存被拒时交出它
        self.best: tuple[ItineraryProposal, ValidationReport] | None = None
        self.loaded_skills: set[EvaluationSkillName] = set()
        self.skill_config = SkillConfig()
        self.lookup_gate: LookupGate | None = None
        self.edit_routes: tuple[UUID, ...] = ()
        self.feedback_hints: dict[str, str] | None = None
        self.feedback_seen: set[str] = set()
        self.feedback_run: UUID | None = None
        self.feedback_staged: PlanDraft | None = None
        # 状态登记与写工具全程持锁串行；CONCURRENT_READS只在登记/结算时持锁，查询本身在锁外。
        self.lock = asyncio.Lock()
        # 并发纯查询的门：相同调用(修正窗口内同一scope)排队，保证失败缓存和“只修正一次”。
        self.gates: dict[tuple[str, str] | tuple[str, str, str], asyncio.Lock] = {}
        self.context: RunContext | None = None
        self.stopping_error = False
        self.paused_tool: str | None = None
        self.external_failures: dict[tuple[str, str], ToolResult] = {}
        self.corrections: set[tuple[str, str, str]] = set()
        self.failed_corrections: dict[tuple[str, str, str], ToolResult] = {}

    def configure_skills(self, config: SkillConfig, *, evaluation: bool) -> None:
        dsn = self.travel.database.engine.url.render_as_string(hide_password=False)
        config.authorize(evaluation=evaluation, dsn=dsn)
        self.skill_config = config
        self.lookup_gate = LookupGate(config.lookup_program) if config.lookup_program else None
        self.feedback_hints = config.feedback_hints()

    async def feedback(
        self, context: RunContext, name: str, result: ToolResult, *, staged: PlanDraft | None = None
    ) -> ToolResult:
        if self.feedback_hints is None and not self.skill_config.record_reflection:
            return result
        frame = await observe_feedback(
            self.travel,
            context,
            name,
            staged=staged,
            selection_required="hotel_selection_required" in result.detail,
            archive=self.skill_config.record_reflection,
        )
        if self.feedback_hints is None:
            return result
        # 从 await 返回到结算没有让出执行；SDK 入口同样在业务事件循环执行。
        if self.feedback_run != context.run_id:
            self.feedback_run = context.run_id
            self.feedback_seen.clear()
        addition = with_hints(feedback_facts(frame), self.feedback_hints, self.feedback_seen)
        return replace(result, draft_feedback=addition) if addition else result

    async def execute(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolResult:
        # 入口编号覆盖缓存、拒绝和并发读，不消耗额外业务调用名额。
        self.invocations += 1
        entered = self.invocations
        if name in CONCURRENT_READS:
            return await self._execute_concurrent(context, name, arguments)
        async with self.lock:
            self.serial_position = entered
            self.issue_after_success = False
            key, scope = call_key(name, arguments), call_scope(name, arguments)
            # 缓存不得绕过run/owner检查，亦不会被无关工具成功清空。
            if self.context is not None and self.context != context:
                return hotel_search_facts(await self._execute(context, name, arguments), name)
            result = self._cached(key, scope)
            if result is None:
                result = self._record(key, scope, await self._execute(context, name, arguments))
            if self.feedback_staged is not None:
                staged, self.feedback_staged = self.feedback_staged, None
                result = await self.feedback(context, name, result, staged=staged)
            elif name in STATE_TOOLS or "hotel_selection_required" in result.detail:
                result = await self.feedback(context, name, result)
            settled = self._with_signalled_skills(name, self._settle(name, arguments, result))
            if (
                self.issue_after_success
                and settled.code is None
                and name == "update_travel_request"
            ):
                self.fresh_request = (context, entered)
            return settled

    async def _execute_concurrent(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolResult:
        """准入与结算同串行路径持锁；只有_perform在锁外，计数在准入时预占，上限不被并发绕过。"""
        key, scope = call_key(name, arguments), call_scope(name, arguments)
        async with self.lock:
            gate = self.gates.setdefault(
                scope if scope in self.corrections else key, asyncio.Lock()
            )
        async with gate:
            async with self.lock:
                if self.context is not None and self.context != context:
                    return hotel_search_facts(await self._execute(context, name, arguments), name)
                cached = self._cached(key, scope)
                admitted = self._admit(context, name, arguments) if cached is None else cached
            result = (
                await self._perform(context, name, arguments, admitted)
                if isinstance(admitted, ToolDefinition)
                else admitted
            )
            attempted = cached is None
            async with self.lock:
                if attempted:
                    result = self._record(key, scope, result)
                if name in STATE_TOOLS or "hotel_selection_required" in result.detail:
                    result = await self.feedback(context, name, result)
                return self._with_signalled_skills(name, self._settle(name, arguments, result))

    def _skill_text(self, name: EvaluationSkillName) -> tuple[SkillUse, str]:
        text = with_repair_rounds(
            self.skill_config.path(name).read_text(encoding="utf-8"), self.max_validations
        )
        return SkillUse(name=name, sha256=hashlib.sha256(text.encode()).hexdigest()), text

    def _with_signalled_skills(self, name: str, result: ToolResult) -> ToolResult:
        if (
            name == "load_skill"
            or self.skill_config.variant == "no_skills"
            or self.skill_config.placement != "layered"
        ):
            return result
        needed = [
            skill
            for skill in signalled_skills(name, result)
            if self.skill_config.enabled(skill) and skill not in self.loaded_skills
        ]
        if not needed:
            return result
        definition = next((tool for tool in DEFINITIONS if tool.name == name), None)
        if definition is None:
            return result
        for skill in needed:
            try:
                body = self._skill_text(skill)
            except (ValueError, OSError):
                continue
            candidate = replace(result, attached_skills=(*result.attached_skills, body))
            if within_result_limit(definition, candidate):
                self.loaded_skills.add(skill)
                result = candidate
        return result

    def _cached(self, key: tuple[str, str], scope: tuple[str, str, str]) -> ToolResult | None:
        result = self.external_failures.get(key) or self.failed_corrections.get(scope)
        if result is not None and result.external and result.external.provisional:
            result = replace(
                result,
                external=result.external.model_copy(update={"provisional": False}),
                suggestion="相同错误参数不能重复查询，请向用户说明需核对的条件",
            )
            self.external_failures[key] = result
            self.failed_corrections[scope] = result
        return result

    def _record(
        self, key: tuple[str, str], scope: tuple[str, str, str], result: ToolResult
    ) -> ToolResult:
        if (
            result.external
            and result.external.kind == "bad_request"
            and result.external.status == 400
        ):
            if scope not in self.corrections:
                self.corrections.add(scope)
                result = replace(
                    result,
                    external=result.external.model_copy(update={"provisional": True}),
                    suggestion="供应商拒绝查询参数；请修正参数一次，不要重复相同请求",
                )
            else:
                self.failed_corrections[scope] = result
        if (
            scope in self.corrections
            and result.code is not None
            and not (result.external and result.external.provisional)
        ):
            self.failed_corrections[scope] = result
        if result.external and result.code is not None:
            self.external_failures[key] = result
        return result

    def _settle(self, name: str, arguments: dict[str, object], result: ToolResult) -> ToolResult:
        if result.external is not None and self.travel.live:
            kind = result.external.kind
            # 供应商尝试失败时地点工具可能成功返回本地快照，不能标为实时证据。
            snapshot = (
                name == "search_places"
                and result.code is None
                and result.data_mode == "snapshot"
                and kind not in (None, "not_found_empty")
            )
            if not snapshot:
                result = replace(result, data_mode=self.travel.live.data_mode)
            elif kind == "quota_exhausted":
                result = replace(
                    result,
                    warnings=(
                        *result.warnings,
                        "本轮只能搜索历史快照。不要反复更换关键词尝试联网。"
                        "优先复用已有地点证据，缺少资料的日期明确标为待核实。",
                    ),
                )
        stale_stage = (
            name == "stage_plan_change"
            and result.code == "conflict"
            and "revision_stale" in result.detail
        )
        if result.code is None:
            self.rejected.clear()
            if name == self.paused_tool:
                self.stopping_error, self.paused_tool = False, None
        elif (
            result.code == "blocked"
            or stale_stage
            or (
                name == "stage_plan_change"
                and bool(
                    {
                        "draft_edit_goal:ambiguous",
                        "draft_edit_goal:absent",
                        "draft_edit_goal:routes",
                        "draft_edit_goal:time",
                        "draft_edit_conflict:route_scope",
                        "draft_edit_conflict:route_gap",
                    }
                    & set(result.detail)
                )
            )
            or (
                name == "update_travel_request"
                and result.code == "validation"
                and ("schema" in result.detail or "request_merge_invalid" in result.detail)
            )
            or (
                name == "present_travel_result"
                and result.code == "validation"
                and "schema" in result.detail
            )
        ) and not {"tool_call_cap", "repeat_blocked"} & set(result.detail):
            self.rejected[call_key(name, arguments)] = tuple(
                tag for tag in result.detail if tag in get_args(ToolReason.__value__)
            )
        if (
            name != "get_weather_forecast"
            and "quota_empty_skipped" not in result.detail
            and "repair_limit" not in result.detail  # 修复上限不终止运行：还要暂存并展示
            and not (result.external and result.external.provisional)
            and (
                result.code
                in {
                    "unavailable",
                    "timeout",
                    "blocked",
                    "rate_limited",
                    "cancelled",
                    "provider_error",
                }
                or stale_stage
                or (result.code is not None and result.external is not None)
            )
        ):
            self.stopping_error = True
            self.paused_tool = name
        if name in {"validate_itinerary", "stage_plan_change"}:
            # 每次校验调用都记录修复轮次(含被拒绝的调用)。
            rounds = (
                f"repair_round:{self.validations}",
                f"max_validations:{self.max_validations}",
            )
            result = replace(
                result, detail=(*result.detail, *rounds), repair_round=max(0, self.validations - 1)
            )
        return hotel_search_facts(result, name)

    async def _execute(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolResult:
        admitted = self._admit(context, name, arguments)
        if isinstance(admitted, ToolResult):
            return admitted
        return await self._perform(context, name, arguments, admitted)

    def _admit(
        self, context: RunContext, name: str, arguments: dict[str, object]
    ) -> ToolDefinition | ToolResult:
        """持锁核对执行归属和被拒调用，登记本次调用。开发配置可额外限制总次数。"""
        definitions = live_definitions(DEFINITIONS) if self.travel.live else DEFINITIONS
        definition = next((d for d in definitions if d.name == name), None)
        if definition is None or (
            name == "load_skill" and self.skill_config.placement == "all_inline"
        ):
            return ToolResult(
                {},
                code="blocked",
                suggestion="请选择已注册的旅行工具",
                detail=("unregistered_tool",),
            )
        if self.context is not None and self.context != context:
            return ToolResult(
                {},
                code="blocked",
                suggestion="执行器不能跨run或用户复用",
                detail=("context_reuse",),
            )
        self.context = context
        if self.max_calls is not None and self.calls >= self.max_calls:
            return ToolResult(
                {}, code="blocked", suggestion="本轮工具次数已达上限", detail=("tool_call_cap",)
            )
        if (original := self.rejected.get(call_key(name, arguments))) is not None:
            return ToolResult(
                {},
                code="blocked",
                suggestion="相同调用刚被拒绝且其间没有成功的调用；请修改输入，或向用户说明无法完成",
                detail=("repeat_blocked", *original),
            )
        self.calls += 1
        return definition

    async def _perform(
        self,
        context: RunContext,
        name: str,
        arguments: dict[str, object],
        definition: ToolDefinition,
    ) -> ToolResult:
        parsed_ok = False
        try:
            live = self.travel.live
            if self.lookup_gate is not None:
                skipped = self.lookup_gate.before(
                    context, name, arguments, live, self.catalog.snapshot_hit
                )
                if skipped is not None:
                    trace(
                        "lookup_stopped",
                        context.run_id,
                        policy=self.skill_config.versions()["lookup"][:16],
                    )
                    return skipped
            schema = (
                EvaluationSkillInput
                if name == "load_skill" and self.skill_config.candidate_names()
                else SCHEMAS[name]
            )
            parsed = schema.model_validate(arguments)
            parsed_ok = True
            observed: list[ExternalAttempt] = []
            deadline = REQUEST_DEADLINE.set(time.monotonic() + definition.timeout_seconds)
            own = CALL_OBSERVATIONS.set(observed)
            try:
                async with asyncio.timeout(definition.timeout_seconds):
                    result = await self._dispatch(context, name, parsed)
                if live and observed:
                    # 优先保留已恢复的请求，逐晚正常核价不覆盖其重试证据。
                    info = next((o for o in observed if o.recovered_from), observed[-1])
                    if live.data_mode == "synthetic" and live.evaluation_today is not None:
                        # 先保留非题设拒绝，避免多次查价时被脚本恢复记录覆盖。
                        info = next(
                            (
                                o
                                for o in observed
                                if supplier_refusal(o, live.evaluation_scripted_recovery)
                            ),
                            info,
                        )
                    result = replace(
                        result,
                        # 回退的实际原因优先于先前已恢复的子请求（例如地理编码）。
                        external=result.external or info,
                        external_skill_needed=any(
                            external_skill_signal(attempt) for attempt in observed
                        ),
                    )
            finally:
                CALL_OBSERVATIONS.reset(own)
                REQUEST_DEADLINE.reset(deadline)
            if any(
                isinstance(items := result.data.get(field), list) and len(items) > 1
                for field in ("segments", "cities")
            ):
                result = replace(result, segmented=True)
            result = hotel_search_facts(result, name)
            if not within_result_limit(definition, result):
                if definition.kind in WRITE_KINDS and result.code is None:
                    return committed_confirmation(result)  # 写入已提交，不能报成没发生
                return ToolResult(
                    {},
                    code="blocked",
                    suggestion="结果过长，请缩小limit或查询范围",
                    detail=("result_too_long",),
                    external=result.external,
                    data_mode=result.data_mode,
                )
            if result.code is None:
                if isinstance(parsed, SkillInput | EvaluationSkillInput):
                    self.loaded_skills.add(parsed.name)
                if isinstance(parsed, PresentationInput) and parsed.component != "choice":
                    revision = (
                        parsed.expected_revision
                        if parsed.component == "hotel_comparison"
                        else result.data.get("request_revision")
                    )
                    if not isinstance(revision, int) or isinstance(revision, bool):
                        raise ServiceError(
                            503,
                            "unavailable",
                            "展示结果缺少条件版本",
                            "presentation_revision_missing",
                        )
                    await self.travel.complete_conversation_task(
                        context, parsed.component, revision
                    )
                elif (
                    isinstance(parsed, HotelSearchInput | RefreshOfferInput)
                    and result.empty
                    and not (
                        isinstance(parsed, HotelSearchInput) and parsed.preview_night is not None
                    )
                ):
                    await self.travel.complete_conversation_task(
                        context, "hotel_comparison", parsed.expected_revision
                    )
            dispatch = self.skill_config.dispatch
            if (
                dispatch
                and isinstance(parsed, HotelSearchInput)
                and result.code is None
                and not result.empty
                and self.calls == 1
                and await self.travel.confirmed_hotel_search(context, parsed.expected_revision)
            ):
                followup = hotel_followup.plan(
                    dispatch.display,
                    context,
                    arguments,
                    result,
                    await self.travel.business_context(context),
                    confirmed=True,
                    first=self.calls == 1,
                    version=self.skill_config.versions()["dispatch"][:16],
                )
                if followup:
                    result = replace(result, hotel_followup=followup)
            if self.lookup_gate is not None:
                self.lookup_gate.after(context, name, arguments, result)
            return result
        except ValidationError as error:
            if parsed_ok and name == "update_travel_request":
                return ToolResult(
                    {},
                    code="unavailable",
                    suggestion="未能核实条件更新后的状态，请先核对当前条件，不要重复提交。",
                    detail=("update_state_unknown",),
                )
            if (
                name == "present_travel_result"
                and arguments.get("component") == "itinerary"
                and "expected_revision" in arguments
            ):
                return ToolResult(
                    {},
                    code="validation",
                    suggestion="两类参数不得混填。展示行程请删除 expected_revision。"
                    "只传 component=itinerary 和暂存返回的 draft_id。不要重新暂存。",
                    detail=("schema", *validation_paths(error)),
                )
            if any(
                item["type"] == "timezone_aware"
                for item in error.errors(include_input=False, include_context=False)
            ):
                return ToolResult(
                    {},
                    code="validation",
                    suggestion="日期时间必须带时区；京都当地时间使用+09:00",
                    detail=("schema", *validation_paths(error)),
                )
            return ToolResult(
                {},
                code="validation",
                suggestion=(PresentationInput.__doc__ or "检查工具参数")
                if name == "present_travel_result"
                else "由模型修正参数，不向用户重复追问已知条件：room_preferences仅用枚举，"
                "未提组省略，无要求用any，不传null；房型明确改值的explicit_fields填"
                "['hard_constraints']（不是bed或room_preferences）；set/clear不得重叠，"
                "typed房型与hard_constraints不得矛盾。"
                if name == "update_travel_request"
                else "检查工具参数；不接受用户/会话身份字段",
                detail=("schema", *validation_paths(error)),
            )
        except ServiceError as error:
            return ToolResult(
                {},
                code=error.code,
                suggestion=str(error),
                external=error.external,
                detail=(
                    f"service:{error.status}",
                    error.reason or "untagged",
                    *(f"missing:{f}" for f in error.fields if f in HOTEL_FIELD_LABELS),
                ),
            )
        except ExternalDataError as error:
            return ToolResult(
                {},
                code=external_code(error.info),
                suggestion=str(error),
                external=error.info,
                detail=("external_data", "validation" if error.validation else "unavailable"),
            )
        except TimeoutError:
            return ToolResult(
                {}, code="timeout", suggestion="本轮工具执行超时", detail=("tool_timeout",)
            )
        except (OSError, ValueError, SQLAlchemyError) as error:
            return ToolResult(
                {},
                code="unavailable",
                suggestion="本地业务数据暂不可用",
                detail=("local_error", type(error).__name__),
            )

    async def _dispatch(self, context: RunContext, name: str, parsed: BaseModel) -> ToolResult:
        if isinstance(parsed, PresentationInput) and parsed.component == "choice":
            if parsed.kind is None or parsed.expected_revision is None:
                raise ServiceError(422, "validation", "选择卡需要kind与条件版本")
            card = await ChoiceService(self.travel).create(
                context, parsed.kind, parsed.expected_revision
            )
            return ToolResult({"component": "choice", **card.model_dump(mode="json")})
        if isinstance(parsed, FormInput):
            card = await ChoiceService(self.travel).create(
                context, "form", parsed.expected_revision, parsed.groups
            )
            return ToolResult({"component": "choice", **card.model_dump(mode="json")})
        if isinstance(parsed, ConversationStateInput):
            # 限于同轮紧随首次实际写入的待办登记。交由原服务重验，不查询最新值、不盲重试。
            issued, self.fresh_request = self.fresh_request, None
            paired = bool(
                self.skill_config.revision_link
                and issued == (context, self.serial_position - 1)
                and parsed.expected_revision == 0
                and parsed.goals
                and not parsed.confirm_details
                and not parsed.cancel
            )
            if self.skill_config.revision_link:
                trace(
                    "link_inspected",
                    context.run_id,
                    eligible=paired,
                    policy=self.skill_config.versions()["revision_link"][:16],
                )
            if paired:
                flow = await self.travel.update_conversation_state(
                    context, parsed, initial_link=True
                )
            else:
                flow = await self.travel.update_conversation_state(context, parsed)
            if paired:
                trace(
                    "revision_relinked",
                    context.run_id,
                    policy=self.skill_config.versions()["revision_link"][:16],
                    accepted=True,
                    source_revision=0,
                    target_revision=1,
                )

            if self.skill_config.dispatch and flow.get("trip_ask_card") == "pending":
                flow["message"] = PENDING
                trace(
                    "form_reminder",
                    context.run_id,
                    policy=self.skill_config.versions()["dispatch"][:16],
                )
            return ToolResult(flow, segmented=flow.pop("segmented", False) is True)
        if isinstance(parsed, SelectHotelInput):
            outcome = await HotelSelectionService(self.travel).from_chat(
                context, parsed.expected_revision
            )
            return ToolResult(outcome)
        if isinstance(parsed, WeatherInput):
            request = await self.travel.read_request(context)
            require_revision(request, parsed.expected_revision)
            live = self.travel.live
            if not live:
                return ToolResult({}, code="unavailable", suggestion="离线模式不提供天气")
            return ToolResult(await city_forecast(live, request), data_mode=live.data_mode)
        if isinstance(parsed, HoldHotelInput):
            if self.travel.live:
                raise ServiceError(
                    403,
                    "blocked",
                    "实时酒店只支持查询和乐天链接，不暂留或下单",
                    "live_hold_disabled",
                )
            booking = await self.bookings.hold(context, parsed)
            return ToolResult(
                booking.card(),
                evidence_ids=(str(booking.evidence_id),),
                warnings=("仅模拟暂留，不是订单；只允许用户在页面独立确认预订",),
            )
        if isinstance(parsed, StageInput):
            snapshot = (
                await decision_archive.before(self.travel, context, parsed)
                if self.skill_config.record_decisions
                else None
            )
            if (
                self.repairs_exhausted
                and self.best is not None
                and isinstance(parsed.change, InitialStage)
                and self.best[0].expected_revision == parsed.change.proposal.expected_revision
            ):  # 修复次数已用完：暂存目前冲突最少的候选，而不是被拒后无草稿
                parsed = StageInput(change=InitialStage(kind="initial", proposal=self.best[0]))
            validations: list[ValidatedProposal] = []

            def observed_check(item: ValidatedProposal) -> None:
                validations.append(item)
                if snapshot is not None:
                    snapshot.checked(item)

            async def stage(arguments: StageInput) -> PlanDraft:
                return await self.plans.stage(
                    context,
                    arguments,
                    before_validate=lambda proposal: self._take_validation(proposal, staging=True),
                    on_validated=observed_check,
                )

            def admit_route() -> bool:
                if self.max_calls is not None and self.calls >= self.max_calls:
                    return False
                self.calls += 1
                return True

            recovery_tags: tuple[str, ...] = ()
            recovered_ids: tuple[str, ...] = ()
            try:
                draft = await stage(parsed)
            except ServiceError as error:
                program = self.skill_config.edit_recovery
                if (
                    program is None
                    or error.reason not in RECOVERABLE
                    or (
                        self.max_validations is not None
                        and self.validations >= self.max_validations
                    )
                ):
                    raise
                try:
                    recovery = await repair_edit(
                        self.planning, context, parsed, program, self.edit_routes, admit_route
                    )
                except (ServiceError, ValidationError):
                    raise error from None
                actions = [a for _, a in recovery.steps]
                trace(
                    "edit_recovery",
                    context.run_id,
                    reason=error.reason,
                    policy=self.skill_config.versions()["edit_recovery"][:16],
                    actions=actions,
                    legs=recovery.queries,
                    retry=bool(recovery.patch),
                )
                if recovery.patch is None:
                    raise
                draft = await stage(StageInput(change=recovery.patch))
                recovery_tags = (error.reason, "recovered_edit", *actions)
                recovered_ids = tuple(
                    str(k)
                    for k in draft.content.proposal(draft.request_revision).evidence_ids()
                    if k not in validations[0].records
                )
            finally:
                if snapshot is not None:
                    await decision_archive.save(self.travel, context, snapshot)
            self._remember(draft.content.proposal(draft.request_revision), draft.validation)
            data = draft.summary()
            if draft.validation.status != "conflict":
                try:  # 偏好合并确认卡不能影响暂存本身
                    cards = await ChoiceService(self.travel).merge_memory_cards(context)
                except ServiceError:
                    cards = []
                if cards:
                    data = {
                        **data,
                        "memory_choices": cards,
                        "memory_note": "服务端已展示一组偏好记忆确认卡（默认记住，"
                        "可改为这次而已/不要记，一次确认）；只提示用户在卡片里确认，不代为保存。",
                    }
            if self.feedback_hints is not None or self.skill_config.record_reflection:
                self.feedback_staged = draft
            return ToolResult(
                data,
                detail=(*recovery_tags, *report_detail(draft.validation)),
                evidence_ids=recovered_ids,
                staged_validation=validations[-1] if validations else None,
            )
        if isinstance(parsed, PlanInput):
            data = await self.plans.get(
                context.user_id, parsed.plan_id, session_id=context.session_id
            )
            if parsed.items_only:
                return compact_plan_items(data, parsed.item_offset)
            return bounded_plan(ToolResult(data))
        if isinstance(parsed, PresentationInput) and parsed.component == "itinerary":
            assert parsed.draft_id is not None
            automatic = AUTO_PRESENTATION.get()
            if automatic and automatic[:2] != (context, str(parsed.draft_id)):
                automatic = None
            data = await self.plans.get_draft(
                context.user_id,
                parsed.draft_id,
                session_id=context.session_id,
                validated=automatic[2].staged_validation if automatic else None,
            )
            validation = data.get("validation")
            unresolved = isinstance(validation, dict) and validation.get("status") == "conflict"
            if automatic and unresolved:
                return ToolResult(
                    {"validation": validation},
                    code="conflict",
                    suggestion="草稿复检发现硬冲突，请按最新报告修正后再展示",
                )
            return bounded_plan(
                ToolResult(
                    data,
                    warnings=(
                        "草稿尚未确认，unknown仍未核实；仅用户确认API能正式保存",
                        *(("草稿仍含未解决硬冲突，回复须如实说明，用户不能确认保存",) * unresolved),
                    ),
                )
            )
        if isinstance(parsed, RouteInput):
            records = await self.planning.routes(context, parsed)
            if self.skill_config.edit_recovery is not None:
                self.edit_routes = (*self.edit_routes, *(f.evidence_id for f in records))[-12:]
            return ToolResult(
                {
                    "routes": [
                        {
                            **record.value,
                            "evidence_id": str(record.evidence_id),
                            "source_ref": record.source_ref,
                            "content_version": record.content_version,
                        }
                        for record in records
                        if isinstance(record.value, dict)
                    ]
                },
                evidence_ids=tuple(str(record.evidence_id) for record in records),
                data_mode=self.travel.live.data_mode if self.travel.live else "fixture",
                warnings=("合成评测数据，路线时长/票价仅作测试",)
                if self.travel.live and self.travel.live.data_mode == "synthetic"
                else ("Google Maps 路线查询，未知时长/票价不猜测",)
                if self.travel.live
                else ("自制双向路段估算，非实时路线或票价；费用按全员估算，无儿童折扣",),
            )
        if isinstance(parsed, ItineraryProposal):
            self._take_validation(parsed)
            report = await self.planning.validate(context, parsed)
            self.last_validation = parsed
            self._remember(parsed, report)
            return ToolResult(
                {
                    **report.feedback(),
                    "repair_rounds_remaining": None
                    if self.max_validations is None
                    else self.max_validations - self.validations,
                },
                detail=report_detail(report),
            )
        if isinstance(parsed, HotelSearchInput | RefreshOfferInput | PresentationInput):
            hotel_result = await self._hotel_result(context, parsed)
            if (
                isinstance(parsed, HotelSearchInput)
                and parsed.segment_arrive
                and not hotel_result.code
            ):
                return replace(hotel_result, segmented=True)
            return hotel_result
        if isinstance(parsed, ConversationRequestPatch):
            # explicit_fields由模型自填：新值须在本轮用户原话里有出处，否则按未声明处理。
            text = await self.travel.trusted_user_text(context)
            current_request = await self.travel.read_request(context)
            actor = parsed
            if self.skill_config.record_decisions:
                patch_input = await decision_archive.before(self.travel, context, actor)
                await decision_archive.save(self.travel, context, patch_input)
            if conflicting_range(actor, text, self.travel.travel_today()):
                return ToolResult(
                    {},
                    code="validation",
                    detail=("date_range_mismatch",),
                    suggestion="本次提交日期与用户明确给出的完整日期区间不符。核对起止年月日后再提交，未修改条件。",
                )
            intent = None
            if (
                self.skill_config.repair_intent
                and self.travel.live
                and self.travel.live.data_mode == "synthetic"
            ):
                from backend.tools.intent_repair import adjacent, propose

                intent = propose(
                    context,
                    current_request,
                    actor,
                    text,
                    today=self.travel.travel_today(),
                    prior=await adjacent(self.travel, context),
                )
                if intent:
                    self.intent_repairs += 1
                    actor = intent.patch
            dispatch = self.skill_config.dispatch
            # 守住已知同行者是基础校验，所有执行档位都适用。
            partial = partial_group(text, current_request, actor)
            party_text = text
            if dispatch and dispatch.party and dispatch.party.audience and not partial:
                party_text = party_statement(text, current_request, actor)
            parsed = guard_child_ages(
                actor,
                text,
                current_request,
                partial_group=partial,
                separate_audience=intent is not None,
            )
            child_rejected = parsed is not actor
            parsed = reconcile_pace(parsed, text, current_request)
            parsed = reconcile_visits(parsed, text, current_request)
            parsed, party_action = recover_party(
                parsed,
                party_text,
                current_request,
                () if child_rejected or partial else self.skill_config.party_actions,
                today=self.travel.travel_today(),
            )
            if self.skill_config.revision_link:
                trace(
                    "party_inspected",
                    context.run_id,
                    eligible=party_action is not None,
                    policy=self.skill_config.versions()["party"][:16],
                )
            added: tuple[str, ...] = ()
            if self.skill_config.intake and not child_rejected and not partial:
                parsed, added = intake.recover(
                    parsed,
                    text,
                    current_request,
                    self.travel.travel_today(),
                    self.skill_config.intake,
                )
            if self.skill_config.intake:
                trace(
                    "intake_inspected",
                    context.run_id,
                    missing=added,
                    blocked=child_rejected or partial,
                    policy=self.skill_config.intake.version()[:16],
                )
            party_clause = False
            if dispatch and dispatch.party and not child_rejected and party_action is None:
                parsed, party_clause = recover_party_clause(
                    parsed, text, current_request, self.travel.travel_today(), dispatch.party
                )
            labels: tuple[str, ...] = ()
            visit_action = False
            if self.skill_config.visit_program:
                before_visit = parsed
                parsed, labels = recover_visits(
                    parsed,
                    text,
                    current_request,
                    self.travel.travel_today(),
                    self.skill_config.visit_program,
                )
                if parsed is before_visit and self.skill_config.dispatch:
                    parsed, labels = recover_clause(
                        parsed,
                        text,
                        current_request,
                        self.travel.travel_today(),
                        self.skill_config.dispatch.clause,
                    )
                    if labels:
                        trace(
                            "clause_recovery",
                            context.run_id,
                            policy=self.skill_config.versions()["dispatch"][:16],
                        )
                visit_action = parsed != before_visit
            elif "register" in self.skill_config.visit_steps:
                parsed, labels = register(parsed, text, current_request, self.travel.travel_today())
            grounded = grounded_fields(
                parsed,
                parsed.explicit_fields,
                text,
                current_request,
                today=self.travel.travel_today(),
            )
            if self.stay_guard == context:
                from backend.tools.stay_window import allow_general_patch

                if not allow_general_patch(parsed, text, current_request, grounded):
                    return ToolResult(
                        {},
                        code="blocked",
                        detail=("unverified_change",),
                        suggestion="不允许以通用更新绕开单边界授权。多段重排需要完整日期与明确指令，尚未写入。",
                    )
            if self.skill_config.party_actions or self.skill_config.intake:
                update = await self.travel.patch_request(
                    context, parsed, source="conversation", explicit_fields=grounded, actor=actor
                )
            else:
                update = await self.travel.patch_request(
                    context, parsed, source="conversation", explicit_fields=grounded
                )
            if intent:
                receipt = dict(
                    request_revision=update.request.revision,
                    changed_fields=update.changed_fields,
                    skipped_fields=update.skipped_fields,
                )
                actual = await self.travel.read_request(context)
                verified = actual == update.request and intent.confirmed(context, actual, receipt)
                trace("intent_repair", context.run_id, verified=verified)
                if not verified:
                    return ToolResult(
                        receipt,
                        code="validation",
                        detail=("request_mismatch",),
                        suggestion="本次修改未完整核实，请重新读取当前条件并澄清差异，暂勿估路或提交。",
                    )
            if (
                self.skill_config.revision_link
                and not update.replayed
                and not update.skipped_fields
                and current_request.revision == actor.expected_revision == 0
                and update.request.revision == 1
                and update.changed_fields
                and not actor.clear
                and not actor.remove_hard_constraints
            ):
                self.issue_after_success = True
            if added and self.skill_config.intake:
                trace(
                    "intake_recovery",
                    context.run_id,
                    fields=added,
                    policy=self.skill_config.intake.version()[:16],
                    written=all(
                        k in update.changed_fields
                        and getattr(update.request, k) == getattr(parsed.set_fields, k)
                        for k in added
                    ),
                )
            if visit_action and not labels:
                trace(
                    "visit_correction",
                    context.run_id,
                    changed="hard_constraints" in update.changed_fields,
                    policy=self.skill_config.versions()["visits"][:16],
                )
            if labels:
                trace(
                    "visit_registration",
                    context.run_id,
                    added=len(labels),
                    written=all(v in update.request.hard_constraints for v in labels),
                    policy=self.skill_config.versions()["visits"][:16],
                )
            if party_text != text:
                trace(
                    "party_audience",
                    context.run_id,
                    policy=self.skill_config.versions()["dispatch"][:16],
                    written=not update.replayed
                    and "child_ages" in update.changed_fields
                    and update.request.child_ages == (),
                )
            if party_clause:
                trace(
                    "party_clause",
                    context.run_id,
                    policy=self.skill_config.versions()["dispatch"][:16],
                    written=not update.replayed
                    and "child_ages" in update.changed_fields
                    and update.request.child_ages == (),
                )
            if party_action:
                trace(
                    "party_recovery",
                    context.run_id,
                    action=party_action,
                    policy=self.skill_config.versions()["party"][:16],
                    written=not update.replayed
                    and "child_ages" in update.changed_fields
                    and update.request.child_ages == parsed.set_fields.child_ages,
                )
            unverified = sorted(
                (set(parsed.explicit_fields) - set(grounded))
                | ({"child_ages"} if child_rejected else set())
            )
            return ToolResult(
                {
                    "request_revision": update.request.revision,
                    "room_preferences": room_choices_view(update.request.hard_constraints),
                    "conversation": (await self.travel.business_context(context))["conversation"],
                    "budget_relation": lodging_budget_relation(update.request).model_dump(
                        mode="json"
                    ),
                    "hotel_requirements": update.request.hotel_requirements(),
                    "changed_fields": update.changed_fields,
                    "skipped_fields": update.skipped_fields,
                    "field_sources": update.field_sources,
                    "message": update_message(
                        update.request, update.changed_fields, update.skipped_fields, quote=fence
                    ),
                },
                segmented=bool(update.request.segments),
                warnings=(
                    "声明为用户明确修改但新值未出现在本轮用户原话中，按未声明处理，不覆盖手填值："
                    + "、".join(unverified)
                    + "；请先向用户确认。"
                    + ("儿童年龄保留原值或待补，不可猜测。" if child_rejected else ""),
                )
                if unverified
                else (),
            )
        if isinstance(parsed, SkillInput | EvaluationSkillInput):
            await self.travel.read_request(context)
            if not self.skill_config.enabled(parsed.name):
                return ToolResult({}, code="validation", suggestion="当前评测未启用该 Skill")
            if parsed.name in self.loaded_skills:
                return ToolResult({"name": parsed.name, "already_loaded": True})
            usage, text = self._skill_text(parsed.name)
            return ToolResult(
                {
                    "name": parsed.name,
                    "version": usage.sha256,
                    "instructions": text,
                }
            )
        if isinstance(parsed, RegionSearchInput):
            await self.travel.read_request(context)
            return region_result(parsed)
        if isinstance(parsed, ContentSearchInput):
            if "prioritize" in self.skill_config.visit_steps or (
                self.skill_config.visit_program and self.skill_config.visit_program.rank
            ):
                result = await self.catalog.query(context, parsed, bind_visits=True)
            else:
                result = await self.catalog.query(context, parsed)
        else:
            if not isinstance(parsed, EntityInput):
                raise ServiceError(422, "validation", "检查工具参数")
            collection = "places" if name == "get_place_facts" else "articles"
            result = await self.catalog.get(context, collection, parsed.entity_id)
        return catalog_result(
            result,
            summary=isinstance(parsed, ContentSearchInput),
            recommend_count=parsed.recommend_count
            if isinstance(parsed, PlaceSearchInput)
            else None,
        )

    @property
    def repairs_exhausted(self) -> bool:
        """修复轮次用完且允许修复（单因素评测只许首次校验，仍照旧拒绝）。"""
        return (
            self.max_validations is not None
            and self.max_validations > 1
            and self.validations >= self.max_validations
        )

    def _remember(self, proposal: ItineraryProposal, report: ValidationReport) -> None:
        if self.best is None or conflict_count(report) < conflict_count(self.best[1]):
            self.best = (proposal, report)

    def _take_validation(self, proposal: ItineraryProposal, *, staging: bool = False) -> None:
        # 不变量：最后已校验候选仍可暂存并重新检查，不增加修复次数。
        if staging and proposal == self.last_validation:
            self.last_validation = None
            return
        if staging and self.repairs_exhausted:
            return  # 暂存永不因修复上限被拒；超出的部分由服务端本地修复，残余冲突如实展示
        if self.max_validations is not None and self.validations >= self.max_validations:
            message = (
                "本次评测仅允许首次校验，不再修复；请说明仍存冲突或未知"
                if self.max_validations == 1
                else f"首次校验和{self.max_validations - 1}轮修复已用完，请说明仍存冲突或未知"
            )
            message += (
                "。不要再调用validate_itinerary，也不要请用户缩小范围。"
                "立即调用stage_plan_change暂存（服务端会暂存冲突最少的候选并自动局部修复，"
                "不增加修复次数；已有draft_id则直接用它），再present_travel_result展示。"
                "回复必须如实写明：服务端自动去掉或调整的项目（草稿repairs）、"
                "仍存的冲突与未知；不确认保存。"
            )
            raise ServiceError(429, "blocked", message, "repair_limit")
        self.validations += 1

    async def _hotel_result(
        self,
        context: RunContext,
        parsed: HotelSearchInput | RefreshOfferInput | PresentationInput,
    ) -> ToolResult:
        warning = (
            ("合成评测数据，不是真实酒店；仅住宿成本，未知明细不猜测",)
            if self.travel.live and self.travel.live.data_mode == "synthetic"
            else ("乐天实时查询，含税和服务费；未知明细不猜测，仅住宿成本，不代表全程预算满足",)
            if self.travel.live
            else ("虚构酒店与模拟价格，非实时库存；仅住宿成本，不代表全程预算满足",)
        )
        if isinstance(parsed, PresentationInput):
            if parsed.expected_revision is None:
                raise ServiceError(422, "validation", "酒店卡片需要条件版本")
            pools = {
                day: pool
                for (revision, day), pool in self.hotel_candidates.items()
                if revision == parsed.expected_revision
            }
            if self.skill_config.dispatch:
                hotel_followup.require_pool(context, parsed.expected_revision, pools)
            known = {key for p in pools.values() for pair in p.quotes.items() for key in pair}
            if set(parsed.offer_ids) <= known:
                # 本轮普通推荐即使模型只抄了部分ID，也用服务端完整候选。点名/数量由原话裁定。
                ids = tuple(offer for p in pools.values() for offer in p.quotes)
                full_pool_dates = frozenset(day for day, p in pools.items() if p.full_search)
            else:
                # 独立比套餐/历史重展保留指定范围；逐项验归属，未知ID不可被替换掉。
                ids, full_pool_dates = parsed.offer_ids, frozenset()
            if not ids:
                raise ServiceError(
                    422, "validation", "当前版本没有本轮可展示的酒店候选，请先按住宿段查询"
                )
            selection: dict[str, object] = {}
            data = await self.hotels.present(
                context,
                parsed.expected_revision,
                ids,
                receipt=selection,
                full_pool_dates=full_pool_dates,
            )
            presented = data["cards"]
            if not isinstance(presented, list):
                raise ServiceError(503, "unavailable", "酒店展示数据异常", "presented_not_list")
            # 可选展示字段为null时省略给工具/页面的重复键；报价身份/金额/资格信息保留。
            # 完整服务读回仍保留显式null，UI模型默认值兼容旧卡；不提高输出长度上限。
            data["cards"] = [
                {
                    key: value
                    for key, value in card.items()
                    if value is not None or key not in HotelDisplayDetails.model_fields
                }
                for card in presented
            ]
            return ToolResult(
                data,
                empty=not presented,
                model_data=compact_hotel_panel(data, presented),
                evidence_ids=tuple(str(card["evidence_id"]) for card in presented),
                commerce_receipt=selection,
                warnings=warning
                if presented
                else (
                    *warning,
                    "已查到候选报价，但没有一份能确认符合当前条件。不能据此判断已满房。"
                    "可贴乐天链接，或先不选酒店，先排行程。",
                ),
                data_mode=self.travel.live.data_mode if self.travel.live else "fixture",
            )
        diagnosis, choice = None, None
        if isinstance(parsed, HotelSearchInput):
            if parsed.preview_night is not None:
                preview = await self.hotels.preview_night(
                    context,
                    parsed.expected_revision,
                    parsed.preview_night,
                    segment_arrive=parsed.segment_arrive,
                    hotel_id=parsed.hotel_id,
                    limit=parsed.limit,
                )
                return ToolResult(
                    preview,
                    empty=not preview["quotes"],
                    warnings=warning,
                    data_mode=self.travel.live.data_mode if self.travel.live else "fixture",
                )
            day = parsed.segment_arrive
            if parsed.hotel_id is None:
                if day is None:
                    before = await self.travel.read_request(context)
                    day = before.start_date if not before.segments else None
                if day is not None:
                    self.hotel_candidates.pop((parsed.expected_revision, day), None)
            records, diagnosis, choice = await self.hotels.search_result(
                context,
                parsed.expected_revision,
                parsed.hotel_id,
                parsed.limit,
                segment_arrive=parsed.segment_arrive,
            )
        else:
            records = await self.hotels.refresh(context, parsed.expected_revision, parsed.offer_id)
        request = await self.travel.read_request(context)
        require_revision(request, parsed.expected_revision)
        if isinstance(parsed, HotelSearchInput) and parsed.hotel_id is None and day is not None:
            self.hotel_candidates[parsed.expected_revision, day] = HotelCandidatePool(
                {UUID(record.entity_id): record.evidence_id for record in records},
                full_search=parsed.limit == HOTEL_CANDIDATE_LIMIT,
            )
        metadata: dict[str, object] = {
            **({"relaxation": diagnosis.model_dump(mode="json")} if diagnosis else {}),
            **({"choice": choice.model_dump(mode="json")} if choice else {}),
        }
        offers, trimmed = bounded_offers(cards(records, request), warning, metadata=metadata)
        return ToolResult(
            {
                "offers": offers,
                **metadata,
            },
            empty=not records,
            evidence_ids=tuple(str(offer["evidence_id"]) for offer in offers),
            warnings=(*warning, TRIMMED_WARNING) if trimmed else warning,
            data_mode=self.travel.live.data_mode if self.travel.live else "fixture",
        )


def catalog_result(
    result: CatalogResult, *, summary: bool = False, recommend_count: int | None = None
) -> ToolResult:
    rows = [
        {
            **(catalog_summary(row) if summary else row),
            "evidence_id": str(record.evidence_id),
            "evidence_status": record.status,
        }
        for row, record in zip(result.rows, result.evidence, strict=True)
    ]
    payload = ToolResult(
        {result.collection: rows},
        external=result.fallback,
        empty=not rows,
        data_mode="synthetic"
        if any(e.data_mode == "synthetic" for e in result.evidence)
        else "live"
        if any(e.data_mode == "live" for e in result.evidence)
        else "snapshot",
        evidence_ids=tuple(str(e.evidence_id) for e in result.evidence),
        warnings=result.warnings
        + (
            ("合成评测数据，不是真实地点；缺失字段仍未知",)
            if any(e.data_mode == "synthetic" for e in result.evidence)
            else ("Google Maps 实时查询，缺失字段仍未知",)
            if any(e.data_mode == "live" for e in result.evidence)
            else ("历史快照非实时事实；缺失字段未知；证据可追溯不等于信息已实时核实",)
        ),
    )

    if summary and result.collection == "places":
        payload = place_suggestions(payload, rows, recommend_count)
        if result.recovery:
            payload = replace(payload, model_data={**payload.data, "recovery": result.recovery})
    return payload


def catalog_summary(row: dict[str, object]) -> dict[str, object]:
    """搜索返回ID/来源与短摘要；完整字段和逐字段来源仍在PG，由详情工具读取。"""
    fields = {
        "city",
        "place_id",
        "article_id",
        "name",
        "title",
        "category",
        "latitude",
        "longitude",
        "coordinate_kind",
        "indoor",
        "opening_hours",
        "source",
    }
    result = {key: value for key, value in row.items() if key in fields}
    text = row.get("text")
    if isinstance(text, str):
        result.update(text=text[:600], text_truncated=len(text) > 600)
    return result


TRIMMED_WARNING = "所有报价引用均已保留；工具回执已精简，调用展示后可在页面查看完整卡片"
OFFER_DROP = ("stay", "request_revision", "image_url")  # 同一次查询共用的入住条件/展示字段


def quote_brief(offer: dict[str, object]) -> dict[str, object]:
    """供模型区别实际报价；详细链接、来源正文与图片保留在页面卡内。"""
    keys = (
        "offer_id",
        "evidence_id",
        "hotel_id",
        "hotel_name",
        "room_type",
        "currency",
        "total",
        "breakfast",
        "refundable",
        "review_average",
        "station_walk_minutes",
        "partner",
        "partner_label",
        "qualification_unknown",
        "room_preference_mismatch",
        "budget_excess",
    )
    return {
        key: value[:100] if isinstance(value, str) else value
        for key in keys
        if (value := offer.get(key)) is not None
    }


def compact_hotel_panel(
    data: dict[str, object], presented: list[dict[str, object]]
) -> dict[str, object]:
    """顺序、住宿段和比较结论与页面一致，模型无需重复接收地址、付款链接和各项税费。"""
    return {**data, "cards": [quote_brief(card) for card in presented]}


def bounded_offers(
    offers: list[dict[str, object]],
    warning: tuple[str, ...],
    *,
    metadata: dict[str, object] | None = None,
) -> tuple[list[dict[str, object]], bool]:
    """逐级减少每份报价的非必要字段；所有候选引用仍按上游顺序可用。"""
    rows = [{k: v for k, v in offer.items() if k not in OFFER_DROP} for offer in offers]

    def fits(batch: list[dict[str, object]]) -> bool:
        probe = ToolResult(
            {"offers": batch, **(metadata or {})},
            evidence_ids=tuple(str(o["evidence_id"]) for o in batch),
            warnings=(*warning, TRIMMED_WARNING),
        )
        return len(json.dumps(probe.payload(), ensure_ascii=False)) <= RESULT_LIMIT - (
            600 if metadata is not None else 0
        )

    if fits(rows):
        return rows, False
    brief = [quote_brief(row) for row in rows]
    if fits(brief):
        return brief, True
    return [{"offer_id": row["offer_id"], "evidence_id": row["evidence_id"]} for row in rows], True


def compact_plan_items(data: dict[str, object], offset: int) -> ToolResult:
    """提供每个稳定ID；实际序列化大小决定页尾，日期沿用日本旅行时区。"""
    cards = data["cards"]
    assert isinstance(cards, list)
    entries = [
        {
            "item_id": card["item_id"],
            "day": datetime.fromisoformat(str(card["start"])).astimezone(TOKYO).date().isoformat(),
            "name": str(card["name"])[:80],
            "locked": card["locked"],
        }
        for card in cards[offset : offset + 40]
    ]
    end = offset + len(entries)
    result = ToolResult(
        {
            "plan_id": data["plan_id"],
            "version": data["version"],
            "request_revision": data["request_revision"],
            "item_count": len(cards),
            "item_ids": entries,
            "next_item_offset": end if end < len(cards) else None,
        }
    )
    while len(entries) > 1 and len(json.dumps(result.payload(), ensure_ascii=False)) > RESULT_LIMIT:
        entries.pop()
        result.data["next_item_offset"] = offset + len(entries)
    return result


def bounded_plan(result: ToolResult) -> ToolResult:
    data = dict(result.data)
    for key, limit in (("cards", 8), ("changes", 6)):
        values = data.get(key)
        if isinstance(values, list):
            data[key] = values[:limit]
            data[key + "_count"] = len(values)
            data[key + "_truncated"] = len(values) > limit
    bounded = replace(result, data=data)
    stays = data.get("hotel_stays")
    if (
        isinstance(stays, list)
        and len(json.dumps(bounded.payload(), ensure_ascii=False)) > RESULT_LIMIT
    ):
        compact: list[dict[str, object]] = []
        for stay in stays:
            if not isinstance(stay, dict):
                continue
            hotel = stay.get("hotel")
            compact.append(
                {
                    **{key: stay[key] for key in ("check_in", "check_out", "hotel_evidence_id")},
                    "hotel": (
                        {
                            "hotel_name": str(hotel.get("hotel_name", ""))[:80],
                            **{
                                key: hotel.get(key)
                                for key in (
                                    "offer_id",
                                    "total",
                                    "currency",
                                    "data_mode",
                                    "expires_at",
                                )
                            },
                        }
                        if isinstance(hotel, dict)
                        else None
                    ),
                }
            )
        data["hotel_stays"] = compact
        data["hotel_stays_compact"] = True
    # 先缩详细差异，再缩卡片；ID/总数/校验警告保留，页面API仍可读取完整内容。
    while len(json.dumps(bounded.payload(), ensure_ascii=False)) > RESULT_LIMIT:
        changes = data.get("changes")
        key = "changes" if isinstance(changes, list) and changes else "cards"
        values = data.get(key)
        if not isinstance(values, list) or len(values) <= (1 if key == "cards" else 0):
            break
        data[key] = values[:-1]
        data[key + "_truncated"] = True
    return bounded
