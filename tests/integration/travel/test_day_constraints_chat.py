"""聊天原话、请求读回、独立坐标样例和逐日检索在真实 PostgreSQL 上串联。"""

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


def test_shanghai_days_and_named_revisit_in_chat(
    article_url: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_catalog, "database_url", lambda _: article_url)
    with TestClient(
        create_app(SessionService(article_url, demo_enabled=True)), backend_options=SELECTOR_OPTIONS
    ) as client:
        assert client.portal
        client.portal.call(import_catalog.main)
        auth = login(client)
        session = client.post("/sessions", headers=auth).json()["session_id"]

        runs = []

        def ask(text: str) -> str:
            message = client.post(
                f"/sessions/{session}/messages",
                json={"text": text, "client_message_id": str(uuid4())},
                headers=auth,
            )
            assert message.status_code == 202, message.text
            path = "/runs/" + message.json()["run_id"]
            assert client.get(path + "/events", headers=auth).status_code == 200
            run = client.get(path, headers=auth).json()
            assert run["status"] == "completed", run
            runs.append(run)
            return str(run["answer"])

        assert "抵达" in ask("第一天我要去静安区玩，第二天去黄浦")
        answer = ask("2026年12 月 10 日落地上海")
        assert "12-10 静安" in answer and "12-11 黄浦" in answer
        ask("12月11日离开，2位成人，无儿童，一间房，全程步行")
        conditions = client.get(f"/sessions/{session}/request", headers=auth).json()
        assert (conditions["end_date"], conditions["transport"]) == ("2026-12-11", "walk")
        answer = ask("推荐第二天的室内景点")
        assert "黄浦样例博物馆" in answer
        assert "静安样例展厅" not in answer and "上海待核实展厅" not in answer
        assert "待核实" in answer
        assert "迪士尼" in ask("第一、二天各去一次迪士尼")
        request = client.get(f"/sessions/{session}/request", headers=auth).json()
        assert request["repeat_visits"][0]["dates"] == ["2026-12-10", "2026-12-11"]
        assert [r["source_quote"] for r in request["day_districts"]] == [
            "第一天我要去静安区玩",
            "第二天去黄浦",
        ]
        assert {r["date_source_quote"] for r in request["day_districts"]} == {
            "2026年12 月 10 日落地上海"
        }

        session = client.post("/sessions", headers=auth).json()["session_id"]
        response = client.patch(
            f"/sessions/{session}/request",
            json={
                "expected_revision": 0,
                "set": {"city": "上海", "start_date": "2026-12-10", "end_date": "2026-12-13"},
            },
            headers=auth,
        )
        assert response.status_code == 200, response.text
        assert "迪士尼" in ask("头两天都去同一个迪士尼园区，第一晚住园区酒店")
        request = client.get(f"/sessions/{session}/request", headers=auth).json()
        assert request["repeat_visits"] == [
            {
                "dates": ["2026-12-10", "2026-12-11"],
                "place_name": "迪士尼园区",
                "source_quote": "头两天都去同一个迪士尼园区",
            }
        ]
        assert "第一晚住园区酒店" in request["hard_constraints"]
        assert "迪士尼" in ask("第一、二天各去一次迪士尼")
        answer = ask("演示：指定日期重游")
        assert "按指定日期" in answer and "暂未选定酒店" in answer
        preview = client.get(
            "/plan-drafts/" + runs[-1]["business_result"]["draft_id"], headers=auth
        )
        assert preview.status_code == 200
        cards = preview.json()["cards"]
        assert [(c["start"][:10], c["name"]) for c in cards] == [
            ("2026-12-10", "迪士尼"),
            ("2026-12-11", "迪士尼"),
        ]
        assert all(
            check["code"] not in {"repeated_place_warning", "required_visit_missing"}
            for check in preview.json()["validation"]["checks"]
        )
