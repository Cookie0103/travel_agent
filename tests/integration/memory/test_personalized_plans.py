"""固定城市、候选与选择策略，改变已确认偏好后检查真正落库的草稿。"""

import asyncio
from datetime import datetime

import pytest

from backend.domain.catalog import ContentSearchInput, PlaceSearchInput
from backend.domain.execution import RunContext
from backend.domain.itinerary import InterestCitation, ItineraryProposal, ProposedItem
from backend.domain.plans import InitialStage, StageInput
from backend.domain.travel_request import RequestPatch
from backend.services.catalog import CatalogService
from backend.services.plans import PlanService
from backend.services.sessions import DemoLogin, SessionService
from backend.services.travel import TravelService
from tests.integration.memory.test_memory import click, proposal
from tests.integration.memory.test_memory_extractor import ScriptedCall, service_for, turn
from tests.integration.travel.test_travel import travel_setup as travel_setup
from tests.unit.domain.test_itinerary import place


@pytest.mark.integration
def test_same_search_different_users_produce_different_drafts(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, origin = travel_setup
    rows = [
        place()
        .model_copy(
            update={"place_id": key, "name": name, "category": category, "opening_hours": "24/7"}
        )
        .model_dump(mode="json")
        for key, name, category in (
            ("p:m", "京都美术馆", "art_gallery"),
            ("p:t", "京都古寺", "temple"),
            ("p:t2", "另一座古寺", "temple"),
            ("p:g", "京都庭园", "garden"),
        )
    ]

    async def catalog(self: CatalogService) -> dict[str, list[dict[str, object]]]:
        return {"places": rows, "articles": []}

    monkeypatch.setattr(CatalogService, "_catalog", catalog)

    async def exercise() -> None:
        sessions = SessionService(travel.database.engine.url, demo_enabled=True)
        try:
            other = await sessions.create_demo_user(DemoLogin())
            for user, interest, expected in (
                (origin.user_id, "寺庙", "p:t"),
                (other.user_id, "庭园", "p:g"),
            ):
                first = await sessions.new_session(user)
                ctx = RunContext(user, first.session_id)
                text = "以后旅行都喜欢" + interest
                _, cards = await proposal(
                    travel,
                    ctx,
                    text,
                    [{"op": "ADD", "key": "interest", "value": interest, "quote": text}],
                )
                await click(travel, ctx, cards[0], "remember")
                trip = await sessions.new_session(user)
                ctx = RunContext(user, trip.session_id)
                current = (
                    await travel.patch_request(
                        ctx,
                        RequestPatch.model_validate(
                            {
                                "expected_revision": 0,
                                "set": {
                                    "city": "京都",
                                    "start_date": "2026-11-03",
                                    "end_date": "2026-11-05",
                                    "adults": 2,
                                },
                            }
                        ),
                    )
                ).request
                state = await travel.business_context(ctx)
                assert state["conversation"]["place_interests"] == (interest,)  # type: ignore[index]
                service = CatalogService(travel)
                args = PlaceSearchInput(city="京都", limit=2)
                found = await service.query(ctx, args)
                assert [r.entity_id for r in found.evidence] == [expected, "p:m"]
                # 完全相同的选点策略：总是取首个候选。
                activity = ProposedItem(
                    place_evidence_id=found.evidence[0].evidence_id,
                    start=datetime.fromisoformat("2026-11-03T10:00+09:00"),
                    end=datetime.fromisoformat("2026-11-03T11:00+09:00"),
                )
                draft = await PlanService(travel).stage(
                    ctx,
                    StageInput(
                        change=InitialStage(
                            kind="initial",
                            proposal=ItineraryProposal(
                                expected_revision=current.revision, items=(activity,)
                            ),
                        )
                    ),
                )
                checks = [c for c in draft.validation.checks if c.code == "place_interest"]
                assert len(checks) == 1 and checks[0].status == "verified"
                assert (
                    interest in checks[0].message
                    and str(found.rows[0]["name"]) in checks[0].message
                )
                named = await service.query(ctx, PlaceSearchInput(city="京都", query="美术馆"))
                assert [r.entity_id for r in named.evidence] == ["p:m"]
                # 明确取消本次兴趣，仍保持用户的长期事实。
                await travel.patch_request(
                    ctx,
                    RequestPatch.model_validate(
                        {"expected_revision": current.revision, "set": {"interests": []}}
                    ),
                )
                assert (await service.query(ctx, args)).evidence[0].entity_id == "p:m"
        finally:
            await sessions.close()

    runner.run(exercise())


@pytest.mark.integration
def test_open_interest_survives_confirmation_and_only_the_guide_quote_is_supported(
    travel_setup: tuple[asyncio.Runner, TravelService, RunContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, travel, origin = travel_setup
    interest = "安静、有庭园、人少的地方"
    utterance = "以后旅行我喜欢" + interest
    quote = "京都小庭园在工作日上午通常较清静。"
    garden = place().model_copy(
        update={
            "place_id": "gplace:test",
            "name": "京都小庭园",
            "category": "garden",
            "opening_hours": "24/7",
        }
    )
    guide = {
        "article_id": "guide:kyoto",
        "title": "京都散步",
        "city": "京都",
        "text": quote,
        "source": garden.source.model_dump(mode="json"),
    }

    async def catalog(self: CatalogService) -> dict[str, list[dict[str, object]]]:
        return {"places": [garden.model_dump(mode="json")], "articles": [guide]}

    monkeypatch.setattr(CatalogService, "_catalog", catalog)

    async def exercise() -> None:
        extractor = ScriptedCall(
            {
                "ops": [
                    {
                        "op": "ADD",
                        "key": "interest",
                        "scope": "long_term",
                        "value": interest,
                        "quote": utterance,
                    }
                ]
            }
        )
        service, _ = service_for(travel, extractor)
        sessions = SessionService(travel.database.engine.url)
        try:
            first = await turn(service, origin, utterance)
            result = await service.memory_settled(first.run_id)
            assert result and len(result.cards) == 1
            await click(travel, origin, result.cards[0], "remember")
            session = await sessions.new_session(origin.user_id)
            ctx = RunContext(origin.user_id, session.session_id)
            current = (
                await travel.patch_request(
                    ctx,
                    RequestPatch.model_validate(
                        {
                            "expected_revision": 0,
                            "set": {
                                "city": "京都",
                                "adults": 2,
                                "start_date": "2026-11-03",
                                "end_date": "2026-11-05",
                            },
                        }
                    ),
                )
            ).request
            search = CatalogService(travel)
            stop = (await search.query(ctx, PlaceSearchInput(city="京都", query="庭园"))).evidence[
                0
            ]
            article = (
                await search.query(ctx, ContentSearchInput(city="京都", query="清静"))
            ).evidence[0]
            visit = ProposedItem(
                place_evidence_id=stop.evidence_id,
                start=datetime.fromisoformat("2026-11-04T10:00+09:00"),
                end=datetime.fromisoformat("2026-11-04T11:00+09:00"),
                interest_citations=(
                    InterestCitation(
                        interest=interest, article_evidence_id=article.evidence_id, quote=quote
                    ),
                ),
            )
            plans = PlanService(travel)
            draft = await plans.stage(
                ctx,
                StageInput(
                    change=InitialStage(
                        kind="initial",
                        proposal=ItineraryProposal(
                            expected_revision=current.revision, items=(visit,)
                        ),
                    )
                ),
            )
            (check,) = (c for c in draft.validation.checks if c.code == "place_interest")
            assert (
                check.status == "unknown" and interest in check.message and quote in check.message
            )
            view = await plans.get_draft(origin.user_id, draft.draft_id, session_id=ctx.session_id)
            assert quote in str(view["validation"])
            assert len(extractor.payloads) == 1
        finally:
            await sessions.close()
            await service.close()

    runner.run(exercise())
