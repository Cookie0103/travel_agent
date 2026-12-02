import json
from pathlib import Path

from eval.v3.phase2_split import CASE_SUITE, frozen_cases, split_identity
from eval.v3.phase3_gates import expected_skills
from eval.v3.skill_health import report


def test_public_skill_report_distinguishes_loads_from_labelled_opportunities(
    tmp_path: Path,
) -> None:
    cases = frozen_cases("reflection")
    expected = next(c.case_id for c in cases if "hotel-comparison" in expected_skills(c))
    other = next(c.case_id for c in cases if "hotel-comparison" not in expected_skills(c))
    manifest = {
        "case_suite": CASE_SUITE,
        "case_split": "reflection",
        "cases_sha256": split_identity("reflection")[1],
    }
    meta = tmp_path / "manifest.json"
    meta.write_text(json.dumps(manifest))
    loaded = {"name": "hotel-comparison"}
    rows = [
        {"case_id": expected, "trial": 1, "skills": [loaded]},
        {"case_id": expected, "trial": 1, "skills": []},
        {"case_id": other, "trial": 1, "skills": [loaded, loaded]},
        {"case_id": other, "trial": 2},
        {"case_id": expected, "trial": 2, "skills": [], "infra_error": "timeout"},
    ]
    trials = tmp_path / "trials.jsonl"
    trials.write_text("\n".join(json.dumps(row) for row in rows))
    output = report(trials)
    assert "2/4 次试验" in output and "至少加载一项的试验为 1/2" in output
    assert "| hotel-comparison | 1/2 | 0/1 | 待测 |" in output
    meta.write_text(json.dumps({**manifest, "skills": {"placement": "all_inline"}}))
    assert "| hotel-comparison | 不适用 | 不适用 | 不适用 |" in report(trials)
