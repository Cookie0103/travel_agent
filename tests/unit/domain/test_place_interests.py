from uuid import uuid4

import pytest

from backend.domain.catalog import place_category
from backend.domain.itinerary import InterestCitation, ItineraryProposal
from backend.domain.place_interests import interest_checks
from tests.unit.domain.test_itinerary import item, place, record


@pytest.mark.parametrize("source", ["linked", "named", "wrong_place", "invented", "wrong_kind"])
def test_subjective_interest_requires_attributable_evidence(source: str) -> None:
    stop = place().model_copy(update={"name": "京都小庭园", "category": "garden"})
    destination = record(stop)
    interest = "安静、有庭园、人少的地方"
    quote = "京都小庭园在工作日上午比较清静。"
    guide = destination.model_copy(
        update={
            "evidence_id": uuid4(),
            "entity_id": "guide",
            "kind": "article",
            "value": {
                "article_id": "guide",
                "title": "本地攻略",
                "city": "京都",
                "text": quote,
                "mentioned_places": [stop.place_id] if source == "linked" else [],
                "source": stop.source.model_dump(mode="json"),
            },
        }
    )
    citation = InterestCitation(
        interest=interest,
        article_evidence_id=guide.evidence_id,
        quote="虚构的攻略文字" if source == "invented" else quote,
    )
    activity = item(destination).model_copy(update={"interest_citations": (citation,)})
    plan = ItineraryProposal(items=(activity,), expected_revision=1)
    if source == "wrong_place":
        stop = stop.model_copy(update={"name": "大阪公园", "aliases": ()})
    elif source == "wrong_kind":
        guide = guide.model_copy(update={"kind": "place"})
    if source in {"wrong_place", "invented", "wrong_kind"}:
        with pytest.raises(ValueError, match="引文"):
            interest_checks((interest,), plan, [stop], {guide.evidence_id: guide})
    else:
        (check,) = interest_checks((interest,), plan, [stop], {guide.evidence_id: guide})
        assert check.status == "unknown" and quote in check.message
    assert place_category(["tourist_attraction", "buddhist_temple"]) == "buddhist_temple"
