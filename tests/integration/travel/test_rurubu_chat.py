"""从默认目录导入、公开文章、消息和持久化工具事件验向日市杂志样页。"""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL

from backend.api.app import create_app
from backend.services.sessions import SessionService
from data import import_catalog
from tests.integration.api.test_sessions import login
from tests.integration.travel.test_article_pages import article_url as article_url
from tests.support.runner import SELECTOR_OPTIONS

pytestmark = pytest.mark.integration
PDF = "https://www.city.muko.kyoto.jp/uploaded/attachment/12610.pdf#page=2"


def test_magazine_navigation_full_text_and_article_origin(
    article_url: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_catalog, "database_url", lambda _: article_url)
    with TestClient(
        create_app(SessionService(article_url, demo_enabled=True)),
        backend_options=SELECTOR_OPTIONS,
    ) as client:
        assert client.portal is not None
        client.portal.call(import_catalog.main)
        owner = login(client)
        session = client.post("/sessions", headers=owner).json()["session_id"]

        def ask(message: str) -> tuple[str, list[str]]:
            result = client.post(
                f"/sessions/{session}/messages",
                json={"text": message, "client_message_id": str(uuid4())},
                headers=owner,
            )
            assert result.status_code == 202, result.text
            run_path = "/runs/" + result.json()["run_id"]
            stream = client.get(run_path + "/events", headers=owner)
            events = [json.loads(s[6:]) for s in stream.text.splitlines() if s.startswith("data: ")]
            answer = client.get(run_path, headers=owner).json()
            assert answer["status"] == "completed", answer
            return answer["answer"], [e["tool_name"] for e in events if e["kind"] == "tool_started"]

        for query, expect_plaza in (
            ("竹の径有什么看点", False),
            ("在向日市去哪看竹篱", True),
            ("向日市的竹林散步看什么", True),
            ("古墳垣在哪个景点能看到", False),
        ):
            answer, tools = ask(query)
            assert "search_content" in tools and "search_places" not in tools
            assert PDF in answer and "2019" in answer and "1.8" in answer
            assert "#take-no-michi" in answer and "古墳垣" in answer
            assert ("#take-no-hiroba" in answer) == expect_plaza

        answer, _ = ask("那现在几点开放？")
        assert "待查" in answer and "2019" in answer and PDF in answer
        assert "00:" not in answer
        rows = [row for row in client.get("/articles").json() if row["city"] == "向日市"]
        assert len(rows) == 2
        plaza = next(row for row in rows if row["title"].endswith("竹の広場"))
        detail = client.get("/articles/" + plaza["article_id"]).json()
        assert detail["source"]["source_ref"] == PDF
        assert detail["passage_address"].endswith("#take-no-hiroba") and detail["print_page"] == 2
        answer, tools = ask(f"请参考攻略 {plaza['article_id']}\n这篇介绍了什么？")
        assert "get_article" in tools and "广场展示" in answer and "#take-no-hiroba" in answer
        # 普通行程条件仍进入条件工具，不能因提到样页所在城市就被吞掉。
        _, tools = ask("2位成人，想去向日市")
        assert "update_travel_request" in tools and "search_content" not in tools
