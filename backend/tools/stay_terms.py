"""实验候选只能提供有限的字面短语，不能提供代码、正则或替用户填写日期。"""

import hashlib
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StayTerms(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    requests: tuple[str, ...] = Field(min_length=1, max_length=40)
    edits: tuple[str, ...] = Field(min_length=1, max_length=40)
    arrival: tuple[str, ...] = Field(min_length=1, max_length=40)
    transfer: tuple[str, ...] = Field(min_length=1, max_length=40)
    departure: tuple[str, ...] = Field(min_length=1, max_length=40)
    veto: tuple[str, ...] = Field(min_length=1, max_length=60)

    @field_validator("*")
    @classmethod
    def literals(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not re.fullmatch(r"[一-龥]{2,12}", v) for v in values):
            raise ValueError("仅允许中文短语")
        return values


# 候选只在已审核的隔离实验装入。再次生成不能覆盖已审版本。
REVIEWED = {
    3: "02b656fbd0f4260ea4da6f44cf6ad9d841548cda0d9f4564369ed4b4cc5ea5df",
    2: "6d9dd8e0cc3107255ed8ed571003d0f9d66477d5ced2f44173f81719466f54b1",
}


def verify_terms(terms: StayTerms) -> None:
    if hashlib.sha256(terms.model_dump_json().encode()).hexdigest() not in REVIEWED.values():
        raise ValueError("未审核的候选日期短语")
