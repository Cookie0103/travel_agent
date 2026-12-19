"""配对口径必须覆盖异常、不同重复次数和样本不确定性。"""

import json
from pathlib import Path

import pytest

from eval.commerce import compare as commerce
from eval.core import paired


@pytest.mark.parametrize("row", [{"commerce": {}, "infra_error": "timeout"}, {}])
def test_incomplete_commerce_is_never_silently_dropped(
    tmp_path: Path, row: dict[str, object]
) -> None:
    path = tmp_path / "trials.jsonl"
    path.write_text(json.dumps(dict(row, case_id="q", repeat=1)), encoding="utf-8")
    with pytest.raises(ValueError, match="商业"):
        commerce.load(path)


def test_parameter_direction_weights_cases_and_needs_sampling_support() -> None:
    a = [paired.Trial(k, i, True, 7.0) for k, i in (("x", 1), ("y", 1), ("y", 2))]
    b = [paired.Trial(t.case_id, t.repeat, True, 17.0 if t.case_id == "x" else 0.0) for t in a]
    sample = paired.compare(a, b)
    assert paired.score_delta(a, b) == sample.score.mean == 1.5
    assert commerce.conclusion(sample, True) == "分不出高下"
    assert commerce.conclusion(paired.compare(a[:1], b[:1]), True) == "分不出高下"
    c = [paired.Trial(t.case_id, t.repeat, True, 10.0) for t in a]
    assert commerce.conclusion(paired.compare(a, c), False) == "分不出高下"
    assert commerce.conclusion(paired.compare(a, c), True) == "候选更高"
    assert commerce.conclusion(paired.compare(c, a), True) == "基线更高"
