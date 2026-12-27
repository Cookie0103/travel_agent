"""历史展示只能支持名称与覆盖范围核对。"""

import pytest

from scripts.devtools.rsi_cards import _coverage, _inspect


def _data(name: str = "東大寺", *, size: int = 1) -> dict[str, object]:
    return {
        "draft_id": "a",
        "status": "staged",
        "request_revision": 2,
        "cards": [
            {
                "item_id": "i",
                "place_evidence_id": "p",
                "route_evidence_id": None,
                "start": "2026-11-06T09:00:00+09:00",
                "end": "2026-11-06T10:00:00+09:00",
                "name": name,
            }
        ],
        "cards_count": size,
        "cards_truncated": size > 1,
        "validation": {"truncated": True},
    }


def test_visible_name_is_neither_complete_evidence_nor_a_future_requirement() -> None:
    messages = ["先去奈良。", "东大寺必去。"]
    assert not _inspect(messages, [(1, _data())])["visible_match"]
    result = _inspect(messages, [(2, _data(size=3)), (2, _data(size=3))])
    assert result["visible_match"]
    assert not result["visible_complete_match"]
    assert not result["untruncated"]
    assert result["drafts"] == 1 and result["presentations"] == 2
    assert not result["replayable"]
    assert not _inspect([*messages, "取消东大寺。"], [(3, _data())])["visible_match"]


def test_inconsistent_or_contradictory_cards_fail_closed() -> None:
    with pytest.raises(ValueError):
        _inspect(["东大寺必去。"], [(1, _data()), (1, _data("奈良公园"))])
    with pytest.raises(ValueError):
        _inspect(["东大寺必去。"], [(1, _data() | {"cards_count": 3})])
    with pytest.raises(ValueError):
        _inspect(["东大寺必去。"], [(2, _data())])


def test_every_failed_attempt_must_be_covered_for_stability() -> None:
    failed = {("a", 1): {"visit"}, ("a", 2): {"visit"}, ("a", 3): set()}
    assert _coverage(failed, {("a", 1)}, {"visit"})["new_stable"] == []
    assert _coverage(failed, {("a", 1), ("a", 2)}, {"visit"})["new_stable"] == ["a"]


def test_current_catalog_supports_names_only_in_the_requested_city() -> None:
    from eval.evolve.draft_examples import catalog

    places = catalog()
    p = next(p for p in places.values() if p.name == "東大寺")
    d = _data()
    assert isinstance(d["cards"], list)
    d["cards"][0].update(source_ref=p.source.source_ref, data_mode="synthetic")
    assert _inspect(["去奈良。东大寺必去。"], [(1, d)], places)["catalog_match"]
    assert not _inspect(["去大阪。东大寺必去。"], [(1, d)], places)["catalog_match"]
    d["cards"][0].update(name="奈良公园")
    with pytest.raises(ValueError):
        _inspect(["去奈良。奈良公园必去。"], [(1, d)], places)


def test_later_cancellation_or_replacement_drops_old_visible_matches() -> None:
    from eval.evolve.draft_examples import catalog

    places = catalog()
    p = next(p for p in places.values() if p.name == "東大寺")
    d = _data()
    assert isinstance(d["cards"], list)
    d["cards"][0].update(source_ref=p.source.source_ref, data_mode="synthetic")
    text = "去奈良。东大寺必去。"
    for messages in ([text, "取消东大寺。"], [text, "取消东大寺。", text]):
        result = _inspect(messages, [(1, d)], places)
        assert not result["catalog_match"] and not result["visible_match"]
    other = _data("奈良公园") | {"draft_id": "b"}
    assert not _inspect([text], [(1, d), (1, other)])["visible_match"]
    assert not _inspect([text], [(1, d | {"expired": True})], places)["catalog_match"]
