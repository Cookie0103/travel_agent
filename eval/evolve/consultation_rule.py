"""只解释有限的字面短语组合。不执行反思器返回的代码或正则表达式。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

type Phrase = Annotated[str, Field(pattern=r"^[一-鿿]{2,15}$")]
type Group = Annotated[tuple[Phrase, ...], Field(min_length=1, max_length=32)]
type Clause = Annotated[tuple[Group, ...], Field(min_length=2, max_length=4)]


class ConsultationRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    any_of: tuple[Clause, ...] = Field(min_length=1, max_length=6)
    except_any: Group

    def matches(self, trusted_text: str) -> bool:
        return not any(p in trusted_text for p in self.except_any) and any(
            all(any(p in trusted_text for p in group) for group in clause) for clause in self.any_of
        )
