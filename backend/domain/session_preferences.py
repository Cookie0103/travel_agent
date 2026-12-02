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

    @classmethod
    def resolve(
        cls, request: TravelRequest, facts: Iterable[tuple[str, str, str]]
    ) -> "SessionDefaults":
        constraints = (*request.hard_constraints, *request.soft_constraints)
        present = {
            "transport": request.transport is not None,
            "pace": pace_of(request) is not None,
            "wake_time": any(c.startswith(PREFIXES["wake"][0]) for c in constraints),
            "evening_end": any(c.startswith(PREFIXES["evening"][0]) for c in constraints),
        }
        values: dict[str, tuple[str, str]] = {}
        for key, value, scope in sorted(facts, key=lambda row: row[2] == "trip"):
            if key not in LONG_TERM_ELIGIBLE or present[key]:
                continue
            if key in ENUM_VALUES and value not in ENUM_VALUES[key]:
                continue
            values[key] = value, scope
        return cls(values)

    @property
    def transport(self) -> Transport | None:
        entry = self.values.get("transport")
        return cast(Transport, entry[0]) if entry else None

    def schedule(self, request: TravelRequest) -> TravelRequest:
        hard = request.hard_constraints
        if pace := self.values.get("pace"):
            hard = (*hard, "节奏：" + pace[0])
        soft = [*request.soft_constraints]
        for key, role in (("wake_time", "wake"), ("evening_end", "evening")):
            if entry := self.values.get(key):
                soft.append(PREFIXES[role][0] + entry[0])
        return request.model_copy(
            update={"hard_constraints": hard, "soft_constraints": tuple(soft)}
        )

    def view(self) -> dict[str, dict[str, str]]:
        return {
            key: {"value": value, "source": scope, "label": VALUE_LABELS.get(value, value)}
            for key, (value, scope) in self.values.items()
        }
