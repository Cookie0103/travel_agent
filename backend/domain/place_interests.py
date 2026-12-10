"""用地点类别核对兴趣。攻略引文说明选点依据，不能证明实时环境。"""

from collections.abc import Mapping
from uuid import UUID

from backend.domain.catalog import Article, Place, category_match
from backend.domain.evidence import EvidenceRecord
from backend.domain.itinerary import ItineraryProposal, ValidationCheck
from backend.domain.travel_request import same_city


def interest_checks(
    interests: tuple[str, ...],
    proposal: ItineraryProposal,
    places: list[Place | None],
    evidence: Mapping[UUID, EvidenceRecord],
) -> list[ValidationCheck]:
    excerpts: dict[str, list[str]] = {}
    for item, place in zip(proposal.items, places, strict=True):
        for citation in item.interest_citations:
            record = evidence[citation.article_evidence_id]
            if record.kind != "article" or record.status != "verified" or not place:
                raise ValueError("选点引文缺少有效的地点或攻略证据")
            article = Article.model_validate(record.value)
            # 通用攻略未必带有跨供应商地点 ID，只接受引句中明确出现的完整地点名。
            named = any(
                len(name.strip()) >= 3 and name in citation.quote
                for name in (place.name, *place.aliases)
            )
            linked = article.mentioned_places == (place.place_id,)
            if (
                article.article_id != record.entity_id
                or not same_city(article.city, place.city)
                or citation.quote not in article.text
                or not (named or linked)
            ):
                raise ValueError("选点引文须来自同城攻略原文，且可对应到所选地点")
            excerpts.setdefault(citation.interest, []).append(
                f"{place.name}（{article.title}）：{citation.quote}"
            )
    results = []
    for interest in dict.fromkeys(interests):
        hits = [
            place.name for place in places if place and category_match(interest, place.category)
        ]
        citations = excerpts.get(interest, [])
        message = f"兴趣「{interest}」"
        if hits:
            message += "，已安排：" + "、".join(dict.fromkeys(hits))
        elif citations:
            message += "，选点参考：" + "；".join(citations[:2]) + "。实际体验与时段仍待确认。"
        else:
            message += "：所选地点暂无可核实的匹配依据。"
        results.append(
            ValidationCheck(
                subject="itinerary",
                code="place_interest",
                status="verified" if hits else "unknown",
                message=message,
            )
        )
    return results
