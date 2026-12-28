"""同状态回放只检验约束登记与检索顺序，不替代模型交付。"""

from collections.abc import Iterator
from datetime import date

import pytest

from backend.domain.travel_request import ConversationRequestPatch, TravelRequest
from backend.domain.visit_policy import VisitProgram, recover
from eval.evolve import visit_search
from eval.evolve.visit_search import FIXED, learn, report

TODAY = date(2026, 10, 24)
NAME = "必去：清水寺"


def _remove(*values: str) -> ConversationRequestPatch:
    return ConversationRequestPatch.model_validate(
        {
            "expected_revision": 1,
            "set": {"hard_constraints": values},
            "explicit_fields": ["hard_constraints"],
            "remove_hard_constraints": [NAME],
        }
    )


@pytest.fixture(scope="module")
def program() -> VisitProgram:
    return learn()


def test_rule_language_is_bounded() -> None:
    for rules in [[["delete", "execute"]], [["delete", "stop"], ["delete", "retain"]]]:
        with pytest.raises(ValueError):
            VisitProgram.model_validate({"rules": rules})


def test_visit_candidate_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """独立记录每轮实际产生的子程序，排除父版评分和没有候选的终止检查。"""
    generate = visit_search._proposals
    rounds: list[list[str]] = []

    def track(
        parent: VisitProgram, world: visit_search.World, results: visit_search.Results
    ) -> Iterator[VisitProgram]:
        batch: list[str] = []
        rounds.append(batch)
        for child in generate(parent, world, results):
            batch.append(child.model_dump_json())
            yield child

    monkeypatch.setattr(visit_search, "_proposals", track)
    run = visit_search.fit()
    sizes = [len(batch) for batch in rounds]
    assert sizes == [row["evaluated"] for row in (*run.initial, *run.screening)]
    assert sizes == [25, 19, 10, 10, 5, 0, 10, 0]
    assert sum(sizes) == 79 and len({child for batch in rounds for child in batch}) == 71
    # 每次记录的改动都来自当轮生成的程序，不能把沿用父版计作更新。
    for batch, row in zip(rounds, (*run.initial, *run.screening), strict=True):
        if batch:
            chosen = VisitProgram.model_validate(row["selected"])
            assert chosen.model_dump_json() in batch


def test_counterfactual_veto_with_fixed_prefix(program: VisitProgram) -> None:
    import json

    from eval.evolve.policy import ARCHIVE, policy

    results = report()
    assert results == json.loads(ARCHIVE.with_name("visits.json").read_bytes())
    assert program == policy().visit_program
    assert results["selected"] == program.model_dump(mode="json")
    assert not results["approved_for_production"]
    assert not results["fallback"]
    assert program != FIXED and program.rank
    patch = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": 2}})
    request = TravelRequest()
    for text in ("不想太赶，清水寺必去。", "清水寺必去，等我确认再登记。"):
        _, previous = recover(patch, text, request, TODAY, FIXED)
        _, learned = recover(patch, text, request, TODAY, program)
        assert bool(previous) != bool(learned)
        assert bool(learned) == text.startswith("不想")
    for text in ("如果有空，清水寺必去。", "朋友说，清水寺必去。", "清水寺不去。"):
        assert recover(patch, text, request, TODAY, program) == (patch, ())


def test_hotel_change_cannot_silently_lose_a_visit(program: VisitProgram) -> None:
    current = TravelRequest(hard_constraints=(NAME, "房型：禁烟"), revision=1)
    patch = _remove("床型：双床")
    alt, labels = recover(patch, "只换酒店，景点不变。", current, TODAY, program)
    assert not labels and not alt.remove_hard_constraints
    assert alt.explicit_fields == patch.explicit_fields and alt.set_fields == patch.set_fields
    assert patch.remove_hard_constraints == (NAME,)
    # 删除未知文本、过期补丁仍由原服务拒绝。
    for bad in (current.model_copy(update={"revision": 2}), TravelRequest(revision=1)):
        assert recover(patch, "只换酒店，景点不变。", bad, TODAY, program)[0] is patch


def test_withdrawal_never_synthesizes_permission_or_deletes_a_second_visit(
    program: VisitProgram,
) -> None:
    other = "必去：金阁寺"
    current = TravelRequest(hard_constraints=(NAME, other), revision=1)
    patch = _remove(NAME, other)
    alt, labels = recover(patch, "取消清水寺。", current, TODAY, program)
    assert alt.set_fields.hard_constraints == (other,) and not labels
    assert alt.remove_hard_constraints == patch.remove_hard_constraints
    assert alt.explicit_fields == patch.explicit_fields
    for text in ("取消金阁寺。", "如果下雨，取消清水寺。", "朋友说取消清水寺。", "不取消清水寺。"):
        assert recover(patch, text, current, TODAY, program)[0] is patch
    undeclared = patch.model_copy(update={"remove_hard_constraints": ()})
    assert recover(undeclared, "取消清水寺。", current, TODAY, program)[0] is undeclared


def test_gate_rejects_net_positive_with_lost_tasks() -> None:
    from eval.evolve.visit_replay import Result
    from eval.evolve.visit_search import accept

    ok, miss = Result(True, True), Result(False, True)
    base = (ok, miss, miss)
    protected = (miss, ok, miss)
    assert not accept(base, protected, (miss, ok, ok))
    assert not accept(base, protected, (ok, miss, ok))
    assert not accept(base, base, base)
    assert accept(base, protected, (ok, ok, ok))
    with pytest.raises(ValueError):
        accept(base, protected, (ok, ok))


def test_data_removal_changes_the_program_without_reading_validation() -> None:
    from eval.evolve.visit_replay import prefixes
    from eval.evolve.visit_search import OFF, evolve

    rows = tuple(p for p in prefixes("reflection") if p.kind == "echo")
    actual, history = evolve(rows, OFF, protect=False)
    assert not actual.rank and len(actual.rules) == 1
    assert history[0]["won"] == len(rows) > 0
    assert evolve((), OFF, protect=False)[0] == OFF


def test_a_later_save_does_not_defer_a_commitment(program: VisitProgram) -> None:
    patch = ConversationRequestPatch.model_validate({"expected_revision": 0, "set": {"adults": 2}})
    _, labels = recover(patch, "清水寺必去，等我确认后保存。", TravelRequest(), TODAY, program)
    assert labels == (NAME,)


def test_budget_changes_exploration_but_never_publishes_a_regression() -> None:
    from eval.evolve.policy import policy
    from eval.evolve.visit_replay import replay

    runs = {k: visit_search.fit(max_rounds=k) for k in (2, 3, 5, 6, 10, 20)}
    final = runs[20]
    assert final.candidate == policy().visit_program
    assert final.stop == runs[10].stop == "no_proposals"
    assert final.checkpoints == runs[10].checkpoints == runs[6].checkpoints
    assert [c["exploring"] for c in final.checkpoints] == [239, 243, 239, 243, 247, 251]
    assert [c["retained"] for c in final.checkpoints] == [239, 243, 243, 243, 243, 251]
    assert [c["lost"] for c in final.checkpoints] == [0, 0, 4, 4, 4, 0]
    assert runs[5].stop == "budget"
    assert runs[5].candidate == runs[3].candidate == runs[2].candidate
    assert runs[5].candidate != runs[5].raw
    for cap, run in runs.items():
        assert run.checkpoints == final.checkpoints[:cap]
        assert sum(r["evaluated"] != 0 for r in run.initial + run.screening) <= cap
        assert all(
            replay(row, run.candidate).passed
            for row in run.train
            if replay(row, visit_search.OFF).passed
        )
    assert {x.kind for x in final.train if not replay(x, runs[5].raw).passed} == {"defer"}
    for bad in (0, -1, True):
        with pytest.raises(ValueError):
            visit_search.fit(max_rounds=bad)


def test_exhaustion_with_no_initial_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(visit_search, "prefixes", lambda _: ())
    run = visit_search.fit(max_rounds=10)
    assert run.candidate == visit_search.OFF
    assert run.stop == "no_proposals" and not run.checkpoints
