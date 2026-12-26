"""登记与消融只能消耗新旅程，保留原有指标和在线隔离。"""

from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from backend.domain.commitments import APPROVED, prioritize, register, stated_visits
from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.providers.claude_agent.budget import TRIANGLE_BATCH, phase2_limits
from eval.evolve.commitments import replay, select_program
from eval.v3.business_suite import COUNTS, locked
from eval.v3.historical import EXPOSED, group
from eval.v3.historical import draw as previous
from eval.v3.triangle import ARMS, LEGACY, draw, has_signal, schedule
from scripts.live.triangle import treatment


def test_registration_and_rotation() -> None:
    cases = draw()
    assert LEGACY.startswith("373df69")
    assert len(cases) == len({c.seed_id for c in cases}) == 18
    prior = (
        previous() + locked(False, sample=True) + [c for c in locked(False) if c.case_id in EXPOSED]
    )
    assert not {c.seed_id for c in cases} & {c.seed_id for c in prior}
    assert list(map(group, cases[:10])) == list(COUNTS)
    assert all(has_signal(c) for c in cases[10:])
    planned = schedule(cases)
    assert len(set(planned)) == len(planned) == 162
    for c in cases:
        rows = [x for x in planned if x[1] == c.case_id]
        assert len(rows) == 9
        for position in range(3):
            assert Counter(x[0] for x in rows[position::3]) == dict.fromkeys(ARMS, 1)
    assert treatment().visit_steps == select_program() == APPROVED


def test_extra_grant_requires_exact_batch_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRAVEL_HISTORY_BATCH", raising=False)
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "263")
    assert phase2_limits()[1] == Decimal(215)
    monkeypatch.setenv("TRAVEL_HISTORY_BATCH", TRIANGLE_BATCH)
    assert phase2_limits() == (Decimal(259), Decimal(263))
    monkeypatch.setenv("TRAVEL_PHASE2_LEDGER_CAP_CNY", "264")
    assert phase2_limits()[1] == Decimal(215)


@pytest.mark.parametrize(
    "text",
    [
        "引用广告：奈良公园必去。",
        "如果天气不错，奈良公园必去。",
        "不去京都了，清水寺必去。",
        "清水寺或金阁寺必须去。",
        "清水寺和金阁寺必去。",
        "清水寺必去，时间紧就算了。",
        "大阪城必去，别记成硬要求。",
        "上次，清水寺必去。",
        "我朋友说，清水寺一定要去。",
        "不用登记，清水寺必去。",
        "清水寺是必去？",
        "清水寺必去，还是取消吧。",
        "可以去清水寺。",
        "一定要去清水寺附近的酒店。",
        "奈良公园必去，下次再去。",
    ],
)
def test_no_ambiguous_commitment(text: str) -> None:
    assert not stated_visits(text)


def test_missing_evidence_does_not_become_delivery() -> None:
    from backend.domain.schedule_rules import must_visit_checks

    text = "大阪城必去。"
    patch = ConversationRequestPatch.model_validate(
        {"expected_revision": 0, "set": {"city": "大阪"}}
    )
    base = TravelRequest(hard_constraints=("房型：禁烟",))
    proposed, added = register(patch, text, base, date.today())
    assert added == ("必去：大阪城",)
    assert not patch.set_fields.hard_constraints
    assert base.hard_constraints == ("房型：禁烟",)
    req = TravelRequest(hard_constraints=proposed.set_fields.hard_constraints)
    assert must_visit_checks(req, [], ())[0].status == "unknown"
    assert must_visit_checks(req, [], [("大阪城",)])[0].status == "conflict"
    assert register(patch, text, TravelRequest(revision=1), date.today()) == (patch, ())
    assert register(patch, text, req, date.today()) == (patch, ())
    rows: list[dict[str, object]] = [{"name": "备选"}, {"name": "大阪城"}]
    assert prioritize(rows, added) == rows[::-1]
    rows.append({"name": "同名", "aliases": ["大阪城"]})
    assert prioritize(rows, added) == rows
    assert replay(("register", "preserve"), "validation")["covered"] == 0
    assert replay(APPROVED, "validation")["covered"] == 3


def test_three_arm_does_not_credit_the_control_for_historical_failures() -> None:
    from eval.v3.business_report import ARMS as pilot
    from scripts.live.triangle_report import three_way, waits
    from tests.unit.eval.test_business_report import samples

    rows = []
    for r in samples():
        if r["arm"] == pilot[0]:
            rows.extend([dict(r, arm="legacy"), dict(r, arm="off")])
        else:
            rows.append(dict(r, arm="on"))
    result = three_way(rows)
    assert set(result["arms"]) == set(ARMS)
    assert result["arms"]["on"]["pass_at_3"] == 1
    assert result["arms"]["off"]["pass_at_3"] == 0.5
    assert result["arms"]["legacy"]["pass_power_3"] == 0.5
    assert set(result["outcomes"]["pilot-1"]) == set(ARMS)
    pair = [r for r in rows if r["arm"] != "legacy"]
    assert waits(pair, ("off", "on"), draws=80)["p95"]["seconds"] == 0.0
    with pytest.raises(ValueError):
        waits([r for r in pair if r["arm"] == "on"], ("off", "on"))


def test_trace_cannot_credit_the_wrong_arm(tmp_path: Path) -> None:
    from scripts.live.triangle_report import events

    log = tmp_path / "trace.log"
    log.write_text(
        'TRACE {"ev":"worker_start","run":"a"}\n'
        'TRACE {"ev":"visit_prioritized","run":"a"}\nTRIAL 1 off case 1 passed\n'
    )
    with pytest.raises(ValueError, match="恢复串组"):
        events(log, [dict(arm="off", case_id="case", status="passed", repeat=1, success=True)], {})
