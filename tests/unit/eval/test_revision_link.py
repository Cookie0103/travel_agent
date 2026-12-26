import json
from pathlib import Path
from typing import Any

import pytest

from backend.tools.skill_config import SkillConfig
from eval.evolve.revision_link import discover, select_link
from scripts.live.quartet import link_opportunities, register
from scripts.live.quartet_worker import LINK, QUARTET, config
from scripts.live.session_report import _proof


def test_only_selected_link_in_local_eval() -> None:
    report = register(False, LINK)
    assert len(report["schedule"]) == 18
    assert {x[1] for x in report["schedule"]}.isdisjoint(QUARTET.ids)
    assert set(report["versions"]["on"]) == {"party", "revision_link"}
    assert not report["versions"]["off"]
    with pytest.raises(ValueError):
        register(True, LINK)
    with pytest.raises(ValueError):
        config("on", LINK).authorize(evaluation=False, dsn="")
    with pytest.raises(ValueError):
        SkillConfig(revision_link=True).authorize(
            evaluation=True, dsn="postgresql://127.0.0.1/travel_agent_eval_" + "0" * 32
        )


def test_learns_only_from_repeated_adjacent_repair_in_reflection(tmp_path: Path) -> None:
    log = tmp_path / "log"

    def row(i: int, name: str, code: str | None = None) -> str:
        return (
            "TRACE "
            + json.dumps(dict(ev="tool_start", call_index=i, run="synthetic", name=name))
            + "\nTRACE "
            + json.dumps(
                dict(
                    ev="tool_end",
                    call_index=i,
                    run="synthetic",
                    ts=f"2026-12-26T10:01:0{i}Z",
                    name=name,
                    code=code,
                    detail=["service:409", "revision_stale"] if code else None,
                )
            )
            + "\n"
        )

    sample = (
        row(1, "update_travel_request")
        + row(2, "update_conversation_state", "conflict")
        + row(3, "update_conversation_state")
    )
    sample = (
        'TRACE {"ev":"worker_start","run":"synthetic"}\n'
        + sample
        + 'TRACE {"ev":"worker_end","run":"synthetic"}\n'
    )
    lines = "".join(
        sample.replace("synthetic", f"synthetic{i}") + f"TRIAL {i} off {cid} {i} passed\n"
        for i, cid in enumerate(("rf-mem-01-a", "rf-mem-01-a", "rf-mem-03-a"), 1)
    )
    log.write_text(lines, encoding="utf-8")
    assert select_link(discover(log))
    for bad in (
        lines.replace("rf-mem-03-a", "rf-mem-01-a"),
        lines.replace("revision_stale", "other"),
        lines.replace('"call_index": 3', '"call_index": 4'),
    ):
        log.write_text(bad, encoding="utf-8")
        assert not select_link(discover(log))
    log.write_text(lines.replace("synthetic2", "synthetic1"), encoding="utf-8")
    with pytest.raises(ValueError):
        discover(log)
    log.write_text(lines.replace("rf-mem", "va-mem"), encoding="utf-8")
    with pytest.raises(ValueError):
        discover(log)


def test_no_credit_without_issuer_and_matching_same_call_receipt() -> None:
    event = dict(ev="revision_relinked", accepted=True, source_revision=0, target_revision=1)
    stream: list[dict[str, Any]] = [
        dict(ev="tool_start", name="update_travel_request", call_index=1),
        dict(ev="tool_end", name="update_travel_request", call_index=1, code=None),
        dict(ev="tool_start", name="update_conversation_state", call_index=2),
        event,
        dict(ev="tool_end", name="update_conversation_state", call_index=2, code=None),
    ]
    assert _proof(stream, event)
    assert _proof(
        [*stream[:3], dict(ev="tool_start", name="search_places", call_index=3), *stream[3:]], event
    )
    fake = dict(event, source_revision=False, target_revision=True)
    assert not _proof([*stream[:3], fake, stream[-1]], fake)
    for idx in (0, 1, 2, 4):
        assert not _proof(stream[:idx] + stream[idx + 1 :], event)
        assert not _proof(
            stream[:idx] + [dict(stream[idx], call_index=4)] + stream[idx + 1 :], event
        )
    for idx in (1, 4):
        assert not _proof(
            stream[:idx] + [dict(stream[idx], code="conflict")] + stream[idx + 1 :], event
        )


def test_prechecks_are_session_deduplicated(tmp_path: Path) -> None:
    p = tmp_path / "log"
    p.write_text(
        'TRACE {"ev":"link_inspected","policy":"a","eligible":true}\n'
        'TRACE {"ev":"party_inspected","policy":"b","eligible":true}\nTRIAL 1\n',
        encoding="utf-8",
    )
    assert (
        link_opportunities(p, [dict(arm="on")], dict(party="b", revision_link="a"))[
            "repairable_sessions"
        ]
        == 1
    )


def test_matching_preflight_required_for_each_action() -> None:
    from scripts.live.session_report import _eligible

    write = dict(ev="revision_relinked", policy="same")
    check = dict(ev="link_inspected", policy="same", eligible=True)
    assert _eligible([check, write], write)
    assert _eligible([check, dict(ev="tool_start", name="search_places"), write], write)
    for other in (
        dict(check, ev="party_inspected"),
        dict(check, policy="old"),
        dict(check, eligible=False),
        dict(ev="tool_end"),
    ):
        assert not _eligible([check, other, write], write)


def test_preflight_warns_before_paying_for_a_single_source() -> None:
    from eval.evolve.revision_link import development_preflight

    assert development_preflight(LINK.ids) == {
        "cases": 3,
        "source_journeys": 3,
        "prefilled_request": 2,
        "possible_sources": {"party": 1, "revision_link": 1, "either": 1},
        "insufficient_source_coverage": True,
    }
    assert not development_preflight(QUARTET.ids)["insufficient_source_coverage"]
    variants = development_preflight((LINK.ids[0], QUARTET.ids[0]))
    assert variants["source_journeys"] == 1 and variants["insufficient_source_coverage"]
    for cases in ((), ("unregistered",), (LINK.ids[0], LINK.ids[0])):
        with pytest.raises(ValueError):
            development_preflight(cases)
