"""本次请求未指定时才应用已确认的会话默认值，保留条件来源。"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import cast

from backend.domain.choices import PREFIXES
from backend.domain.memory import ENUM_VALUES, LONG_TERM_ELIGIBLE, VALUE_LABELS
from backend.domain.travel_request import Transport, TravelRequest, pace_of


@dataclass(frozen=True)
class SessionDefaults:
    values: dict[str, tuple[str, str]]
    interests: tuple[str, ...] = ()

    @classmethod
    def resolve(
        cls,
        request: TravelRequest,
        facts: Iterable[tuple[str, str, str]],
        *,
        explicit_interests: bool = False,
    ) -> "SessionDefaults":
        constraints = (*request.hard_constraints, *request.soft_constraints)
        present = {
            "transport": request.transport is not None,
            "pace": pace_of(request) is not None,
            "wake_time": any(c.startswith(PREFIXES["wake"][0]) for c in constraints),
            "evening_end": any(c.startswith(PREFIXES["evening"][0]) for c in constraints),
        }
        values: dict[str, tuple[str, str]] = {}
        interests: dict[str, list[str]] = {"long_term": [], "trip": []}
        for key, value, scope in sorted(facts, key=lambda row: row[2] == "trip"):
            if key == "interest":
                interests[scope].append(value)
                continue
            if key not in LONG_TERM_ELIGIBLE or present[key]:
                continue
            if key in ENUM_VALUES and value not in ENUM_VALUES[key]:
                continue
            values[key] = value, scope
        saved = tuple(dict.fromkeys((*interests["trip"], *interests["long_term"])))[:20]
        return cls(values, request.interests if request.interests or explicit_interests else saved)

    @property
    def transport(self) -> Transport | None:
        entry = self.values.get("transport")
        return cast(Transport, entry[0]) if entry else None

    def schedule(self, request: TravelRequest) -> TravelRequest:
        hard = request.hard_constraints
        if (pace := self.values.get("pace")) and pace_of(request) is None:
            hard = (*hard, "节奏：" + pace[0])
        soft = [*request.soft_constraints]
        for key, role in (("wake_time", "wake"), ("evening_end", "evening")):
            if entry := self.values.get(key):
                soft.append(PREFIXES[role][0] + entry[0])
        return request.model_copy(
            update={
                "hard_constraints": hard,
                "soft_constraints": tuple(soft),
                "interests": self.interests,
            }
        )

    def view(self) -> dict[str, dict[str, str]]:
        return {
            key: {"value": value, "source": scope, "label": VALUE_LABELS.get(value, value)}
            for key, (value, scope) in self.values.items()
        }
