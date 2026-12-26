"""真实卡片点选的回执只支持同用户同会话当轮。旧批次仍按原事件判定。"""

from dataclasses import replace

import pytest
from sqlalchemy import URL

from backend.providers.claude_agent.budget import QUARTET_BATCH
from eval.core.database import DatabaseEvaluation
from eval.v3.run import collect
from eval.v3.score import claim_summary
from eval.v3.user import without_clicked_cards
from tests.integration.eval.test_eval_v3_smoke import in_eval_db, make, play

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("enabled", [False, True])
def test_verified_click_is_bound_to_one_turn_and_never_backfilled(
    postgres_url: URL, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", QUARTET_BATCH if enabled else "prior-batch")
    case = make(
        user_script=[
            {"say": "出卡"},
            {"card": {"kind": "pace", "option": "relaxed"}},
            {"say": "好的，按这个选。（点击pace卡：relaxed）"},
            {"new_session": True},
            {"say": "你好"},
            {"switch_user": "B"},
            {"say": "你好"},
        ]
    )

    async def body(business: DatabaseEvaluation) -> None:
        result, events, orders = await play(business, case)
        assert not result.infra_error and result.card_clicks == 1
        obs = await collect(business, case, result, events, orders)
        clicked = [t.claim_facts.clicked_kind if t.claim_facts else None for t in obs.turns]
        assert clicked == [None, "pace" if enabled else None, None, None, None]
        # 重用实际数据库回执，仅替换被评分的助手说明，模拟无新卡的回复轮。
        for idx in (1, 2, 3, 4):
            t = replace(obs.turns[idx], answer="已收到你提交的选择卡。", events=())
            proof = replace(obs, turns=(t,))
            assert claim_summary(proof)[0] == (() if enabled and idx == 1 else ("card",))
            assert claim_summary(without_clicked_cards(proof))[0] == ("card",)

    in_eval_db(postgres_url, body)
