"""供评测诊断的封闭参数事实；不记录自由文本、引用或业务ID。"""

from datetime import date
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from backend.domain.choices import ChoiceKind
from backend.domain.memory import MemoryKey, MemoryScope

SkillName = Literal[
    "hotel-comparison",
    "itinerary-revision",
    "multi-city",
    "budget-relaxation",
    "external-errors",
    "repair-limit",
    "trip-intake",
    "day-planning",
    "preference-memory",
    "place-selection",
    "route-estimation",
    "weather-planning",
    "hotel-pick",
    "ota-handoff",
    "budget-scope",
    "hotel-room-plans",
    "draft-review",
    "draft-resume",
    "content-reading",
    "booking-hold",
]

ExperimentSkillName = Literal[
    "evolution-candidate", "evolution-candidate-2", "evolution-candidate-3"
]
EvaluationSkillName = SkillName | ExperimentSkillName
EXPERIMENTAL_SKILLS: tuple[ExperimentSkillName, ...] = get_args(ExperimentSkillName)

ChoiceOptionId = Literal[
    "standard", "intensive", "relaxed", "accept", "keep", "remember", "trip", "reject", "confirm"
]


class SkillUse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: EvaluationSkillName
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class MemoryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: MemoryKey | None = None
    scope: MemoryScope | None = None
    op: Literal["ADD", "UPDATE", "INVALIDATE"] | None = None


class ToolArgumentFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    ops: tuple[MemoryArguments, ...] = Field(default=(), max_length=5)
    component: Literal["hotel_comparison", "itinerary", "choice"] | None = None
    kind: ChoiceKind | None = None
    segment_arrive: date | None = None
    preview_night: date | None = None
    option_id: ChoiceOptionId | None = None
    skill_name: EvaluationSkillName | None = None


def _fields(
    model: type[BaseModel], raw: dict[str, object], names: tuple[str, ...]
) -> dict[str, object]:
    selected: dict[str, object] = {}
    for name in names:
        if name not in raw:
            continue
        try:
            selected[name] = TypeAdapter(model.model_fields[name].annotation).validate_python(
                raw[name]
            )
        except ValidationError:
            pass  # 未通过封闭类型的值是未知，绝不把错误值变成自由文本。
    return selected


def argument_facts(name: str, arguments: dict[str, object]) -> ToolArgumentFacts:
    data: dict[str, object] = {}
    if name == "memory_extractor" and isinstance(ops := arguments.get("ops"), list):
        data["ops"] = tuple(
            MemoryArguments.model_validate(_fields(MemoryArguments, op, ("key", "scope", "op")))
            for op in ops[:5]
            if isinstance(op, dict)
        )
    if name == "load_skill":
        data.update(
            _fields(ToolArgumentFacts, {"skill_name": arguments.get("name")}, ("skill_name",))
        )
    if name == "present_travel_result":
        data.update(_fields(ToolArgumentFacts, arguments, ("component", "kind")))
    if name == "search_hotel_offers":
        for key in ("segment_arrive", "preview_night"):
            raw = arguments.get(key)
            if isinstance(raw, str) and len(raw) == 10:
                try:
                    data[key] = date.fromisoformat(raw)
                except ValueError:
                    pass
    return ToolArgumentFacts.model_validate(data)
