"""闭合记忆操作和引用来源；用户原文规范化不允许工具文本混入。"""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.domain.memory import MemoryOperation, quote_matches, quote_source_valid
from backend.tools.travel import DEFINITIONS


def test_quote_matching_normalizes_width_and_whitespace_but_requires_substring() -> None:
    assert quote_matches("我喜欢ＡＢＣ　和公共交通", "ABC 和公共交通")
    assert not quote_matches("我只想去京都", "喜欢奢华酒店")


@pytest.mark.parametrize(
    ("prompt", "quote", "expected"),
    [
        ("我喜欢ＡＢＣＤ的画", "ABCD", True),
        ("我喜欢特种兵旅行", "特种兵", False),
        ("特　种 兵", "特种兵", True),
        ("京都酒店", "    ", False),
    ],
)
def test_quote_source_applies_normalized_length_and_whole_message_exception(
    prompt: str, quote: str, expected: bool
) -> None:
    assert quote_source_valid(prompt, quote) is expected


def test_extractor_prompt_explains_key_specific_values() -> None:
    from backend.agent.persona import evaluation_judge_prompt

    schema = MemoryOperation.model_json_schema()["properties"]["value"]
    for description in (schema.get("description", ""), evaluation_judge_prompt("memory")):
        assert all(
            word in description
            for word in ("pace", "特种兵", "transport", "transit", "companion_pattern", "solo")
        )
    assert all(d.name != "propose_memory" for d in DEFINITIONS)


@pytest.mark.parametrize(
    "bad",
    [
        {"key": "system_prompt"},
        {"value": "任意节奏"},
        {"op": "CONFIRM"},
        {"op": "UPDATE"},
        {"target_fact_id": str(uuid4())},
    ],
)
def test_memory_operations_reject_open_keys_values_and_missing_targets(
    bad: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        MemoryOperation.model_validate(
            {
                "op": "ADD",
                "key": "pace",
                "value": "特种兵",
                "scope": "long_term",
                "quote": "喜欢特种兵",
                **bad,
            }
        )


def test_refusing_storage_is_distinct_from_a_negative_preference() -> None:
    from backend.domain.memory import MemoryOperation, allows_personal_proposal

    def allowed(text: str, quote: str) -> bool:
        return allows_personal_proposal(
            [text], MemoryOperation(op="ADD", key="interest", quote=quote, value=quote)
        )

    assert allowed("我特别喜欢摄影，请记住。", "特别喜欢摄影")
    assert allowed("我平时不要早起，请帮我记下来。", "平时不要早起")
    assert not allowed("我喜欢健行，别把这条存进我的档案。", "我喜欢健行")
    assert not allowed("同事喜欢摄影，不要把这个算在我头上。", "喜欢摄影")
    assert not allowed("我喜欢健行，别给我记！", "我喜欢健行")


@pytest.mark.parametrize(
    ("text", "quote", "allowed"),
    [
        ("同事喜欢温泉，别当成我的偏好。我平时喜欢摄影，请记住。", "我平时喜欢摄影", True),
        ("同事喜欢温泉，我平时喜欢摄影。", "我平时喜欢摄影。", True),
        ("同事喜欢摄影，也喜欢逛博物馆。", "喜欢逛博物馆", False),
        ("同事说“旅行嘛，喜欢泡温泉，也喜欢看雪”。", "喜欢泡温泉", False),
        ("我平时喜欢摄影，这个别记，先查酒店。", "我平时喜欢摄影", False),
        ("我平时喜欢摄影，这个不要存。", "我平时喜欢摄影", False),
    ],
)
def test_ownership_follows_the_quoted_subject(text: str, quote: str, allowed: bool) -> None:
    from backend.domain.memory import MemoryOperation, allows_personal_proposal

    op = MemoryOperation(op="ADD", key="interest", quote=quote, value=quote)
    assert allows_personal_proposal([text], op) is allowed


def test_retraction_and_third_party_pace_block_automatic_proposals() -> None:
    from backend.domain.memory import MemoryOperation, allows_personal_proposal

    op = MemoryOperation(op="ADD", key="pace", quote="平时都喜欢慢节奏", value="慢节奏")
    assert not allows_personal_proposal(["同事平时都喜欢慢节奏的旅行"], op)
    assert not allows_personal_proposal(
        ["我平时都喜欢慢节奏", "刚才说的是我同事，我自己没这个爱好。"], op
    )


@pytest.mark.parametrize(
    ("sources", "allowed"),
    [
        (["我喜欢温泉，但我不希望你记录这个偏好。"], False),
        (["我喜欢温泉。我不希望你记录。"], False),
        (["我喜欢温泉，但我自己不希望保存。"], False),
        (["这句话不要记住，我喜欢温泉。"], False),
        (["别记录，我喜欢温泉。"], False),
        (["别记录我的偏好，我喜欢温泉。"], False),
        (["不要保存我的个人偏好。我喜欢温泉。"], False),
        (["我不希望你记录我的偏好，我喜欢温泉。"], False),
        (["请别保存我的偏好。还有，我喜欢温泉。"], False),
        (["我不希望你记录我的任何个人偏好。我喜欢摄影。我喜欢温泉。"], False),
        (["同事喜欢摄影，别当成我的偏好。我喜欢温泉，请记住。"], True),
        (["我喜欢摄影，摄影这个偏好别记。我喜欢温泉，请记住。"], True),
        (["我喜欢温泉，请按原话保存。"], True),
        (["朋友原话是喜欢温泉。"], False),
        (["别记住，我喜欢温泉。"], False),
        (["我喜欢温泉。", "刚才我叫你记录了吗？"], False),
        (["我喜欢温泉。", "刚才我叫你记录了吗"], False),
        (["我喜欢温泉。", "这是我同事说的。"], False),
        (["我喜欢温泉。", "先查酒店。"], False),
        (["我喜欢温泉。", "按刚才的记住。"], True),
        (["我喜欢温泉，但我不喜欢早起。"], True),
        (["我喜欢温泉。但我喜欢摄影，这一条别记。"], True),
    ],
)
def test_storage_refusal_is_not_a_new_preference_subject(sources: list[str], allowed: bool) -> None:
    from backend.domain.memory import MemoryOperation, allows_personal_proposal

    op = MemoryOperation(op="ADD", key="interest", value="喜欢温泉", quote="喜欢温泉")
    assert allows_personal_proposal(sources, op) is allowed
