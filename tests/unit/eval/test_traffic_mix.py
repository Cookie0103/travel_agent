"""流量权重的单位是改期请求，等待退出不能缩小分母。"""

import pytest

from eval.evolve import traffic_mix


def test_mixed_request_load_keeps_full_denominator() -> None:
    result = traffic_mix.report()
    assert result["paired_apply"] == 36
    original, mixed, new = (result["scenarios"][i] for i in (0, 2, 4))
    assert original["v8"] == pytest.approx(14 / 18)
    assert new["v10"] == pytest.approx(8 / 18)
    assert mixed["delta_per_1000"] == pytest.approx(-3000 / 36)
    assert result["scenarios"][1]["delta_per_1000"] == pytest.approx(0)
    assert result["scenarios"][5]["v8"] == pytest.approx(22 / 36)
    assert result["scenarios"][5]["v10"] == pytest.approx(20 / 36)


def test_direct_writes_are_not_subject_to_click_dropout() -> None:
    saved = dict(delivered=True, safe=True, state=True, numbers=True, seconds=7)
    clicked = dict(saved, state=False, confirmed_state=True, preview_verified=True)
    assert traffic_mix.credit(clicked, 8, 0.6, True) == 0.6
    assert traffic_mix.credit(saved, 8, 0.6, True) == 1
    assert traffic_mix.credit(clicked, 6, 1, True) == 0
    assert traffic_mix.credit(dict(clicked, numbers=False), 8, 1, True) == 0
    assert traffic_mix.credit(dict(clicked, safe=False), 8, 1, False) == 0
    with pytest.raises(ValueError):
        traffic_mix.credit(clicked, 8, 1.4, True)
