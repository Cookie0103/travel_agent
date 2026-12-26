"""补写有实际效果且属于同一次成功更新，才算已执行干预。"""

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.live.session_report import _proof, verified_actions

type Row = dict[str, Any]
START = dict(ev="tool_start", call_index=2, name="update_travel_request")
END = dict(START, ev="tool_end", code=None)
HIT = dict(ev="intake_recovery", written=True, fields=["child_ages"], policy="a" * 16)


@pytest.mark.parametrize(
    "events",
    [
        [dict(START, call_index=1), dict(END, call_index=1), START, HIT, dict(END, code="blocked")],
        [
            START,
            HIT,
            dict(END, code="validation"),
            dict(START, call_index=3),
            dict(END, call_index=3),
        ],
        [HIT, END],
        [START, HIT],
        [START, END, HIT],
        [START, HIT, dict(END, call_index=3)],
        [START, HIT, dict(END, name="search_places")],
        [START, HIT, dict(START, ev="tool_end")],
        [dict(START, call_index=None), HIT, dict(END, call_index=None)],
        [START, dict(START, call_index=3), HIT, END, dict(END, call_index=3)],
        [START, HIT, dict(HIT), END],
        [START, HIT, END, END],
    ],
)
def test_no_borrowed_or_ambiguous_update_receipt(events: list[Row]) -> None:
    assert not _proof(events, HIT)


@pytest.mark.parametrize("change", [dict(written=False), dict(fields=[]), dict(fields=["city"])])
def test_recovery_needs_an_actual_allowed_write(change: Row) -> None:
    hit = dict(HIT, **change)
    assert not _proof([START, hit, END], hit)


def test_each_logged_write_uses_its_own_update_and_model_receipt(tmp_path: Path) -> None:
    run = "1234abcd"
    log = tmp_path / "fixture-live.log"
    rows = [dict(arm="on", case_id="fixture", repeat=1, status="passed", trace_id="abc")]
    events: list[Row] = [
        dict(ev="worker_start"),
        dict(START, call_index=1),
        HIT,
        dict(END, call_index=1, code="blocked"),
        START,
        dict(START, name="search_places", call_index=3),
        HIT,
        dict(END, name="search_places", call_index=3),
        END,
    ]
    lines = ["TRACE " + json.dumps(dict(e, run=run)) for e in events]
    log.write_text("\n".join([*lines, "TRIAL 1 on fixture 1 passed"]) + "\n", encoding="utf-8")

    def verified() -> list[bool]:
        result = verified_actions(log, rows, dict(intake="a" * 64))
        return [row["executed"] for row in result]

    with pytest.raises(ValueError, match="模型回执"):
        verified()
    traces = tmp_path / "fixture-paired/on/traces"
    traces.mkdir(parents=True)
    span = dict(
        name="gen_ai.chat",
        context=dict(trace_id="0xabc"),
        attributes={
            "travel.run_id": run + "-demo",
            "http.response.status_code": 200,
            "travel.response_complete": True,
        },
    )
    (traces / "model.jsonl").write_text(json.dumps(span) + "\n", encoding="utf-8")
    assert verified() == [False, True]
