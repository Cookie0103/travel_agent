"""留出入口只使用自制数据，读题前核对登记，落盘前移除正文。"""

import hashlib
import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest

from backend.domain.execution import RunContext
from backend.providers.claude_agent import live
from eval.v3 import phase2_split, run
from eval.v3.edit_observation import INTERACTION_VERSION
from eval.v3.score import SCORING_VERSION

SENSITIVE = "自制盲测正文标记"


def register_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: dict[str, object]
) -> Path:
    path = tmp_path / "holdout.jsonl"
    raw = (json.dumps(case, ensure_ascii=False) + "\n").encode("utf-8")
    path.write_bytes(raw)
    registration = phase2_split.SplitRegistration(
        file=f"{path.name} (outside this directory)",
        file_sha256=hashlib.sha256(raw).hexdigest(),
        count=1,
        cases=(
            phase2_split.CaseRegistration(
                case_id="unit-h",
                seed_id="unit-seed",
                category="main_flow",
                sha256=phase2_split.digest(case, ascii_only=False),
            ),
        ),
        seed_ids=("unit-seed",),
    )
    manifest = phase2_split.Manifest(
        version="p2v2.1", holdout_revision=2, splits={"holdout": registration}
    )
    monkeypatch.setattr(phase2_split, "registration", lambda _: manifest)
    return path


def test_holdout_loads_only_bytes_matching_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case: dict[str, object] = {
        "case_id": "unit-h",
        "seed_id": "unit-seed",
        "category": "main_flow",
        "title": "仅此自制样本",
        "user_script": [{"say": SENSITIVE}],
        "rubric": [{"id": f"r{i}", "q": "q"} for i in range(3)],
    }
    path = register_sample(tmp_path, monkeypatch, case)
    cases, checksum = phase2_split.holdout_cases(path, tmp_path)
    assert [row.case_id for row in cases] == ["unit-h"]
    assert checksum == hashlib.sha256(path.read_bytes()).hexdigest()
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="哈希"):
        phase2_split.holdout_cases(path, tmp_path)


def test_holdout_schema_failure_keeps_input_out_of_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case: dict[str, object] = {
        "case_id": "unit-h",
        "seed_id": "unit-seed",
        "category": "main_flow",
        "title": SENSITIVE,
        "unregistered": SENSITIVE,
    }
    path = register_sample(tmp_path, monkeypatch, case)
    with pytest.raises(ValueError, match="格式") as error:
        phase2_split.holdout_cases(path, tmp_path)
    assert SENSITIVE not in str(error.value)


def test_holdout_results_only_keep_outcomes_and_resume_metadata() -> None:
    raw: dict[str, object] = {
        "case_id": "unit-h",
        "category": "main_flow",
        "seed_id": "unit-seed",
        "trial": 1,
        "repeat": 1,
        "success": False,
        "first_pass": False,
        "paid_stage": "D",
        "scoring_version": SCORING_VERSION,
        "interaction_version": INTERACTION_VERSION,
        "infra_error": None,
        "turns": [{"user": SENSITIVE, "answer": SENSITIVE}],
        "reason": SENSITIVE,
        "cost_cny": "0.11",
        "transcript_path": SENSITIVE,
        "conditional_reply_count": 1,
        "conditional_reply_predicates": [["tail:no_draft"]],
        "checks": [
            {"id": "failed", "tier": "hard", "outcome": "unknown", "detail": SENSITIVE},
            {"id": "passed", "tier": "hard", "outcome": "pass", "detail": SENSITIVE},
            {"id": "absent", "tier": "soft", "outcome": "n/a", "detail": SENSITIVE},
        ],
    }
    redacted = run.holdout_row(raw)
    assert redacted["failed_check_ids"] == ["failed"]
    assert redacted["scoring_version"] == SCORING_VERSION
    assert redacted["interaction_version"] == INTERACTION_VERSION
    assert redacted["conditional_reply_predicates"] == [["tail:no_draft"]]
    assert "cost_cny" not in redacted and "turns" not in redacted
    assert SENSITIVE not in repr(redacted)
    assert run.completed_keys([redacted], 1, paid_stage=True) == {("unit-h", 1)}


def test_holdout_rejects_incompatible_mode_before_opening_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Path, "read_bytes", lambda _: pytest.fail("留出路径被读取"))
    with pytest.raises(SystemExit) as rejected:
        run.main(["--holdout", str(tmp_path / "holdout.jsonl"), "--case-id", "unit-h"])
    assert rejected.value.code == 2
    assert "付费完整盲测" in capsys.readouterr().err


def test_private_worker_keeps_its_evidence_off_stdout_and_outside_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    context = RunContext(uuid4())
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-fixture")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DAILY_BUDGET_CNY", "5")
    monkeypatch.setenv("DAILY_BUDGET_USD", "0")
    monkeypatch.setattr(live, "find_cli", lambda _: tmp_path / "offline-cli")
    monkeypatch.setattr(live, "serve", lambda _: nullcontext("http://127.0.0.1:9999"))
    monkeypatch.setattr(
        live, "run_process", lambda *a, **k: subprocess.CompletedProcess([], 0, "2.1.114", "")
    )

    def worker(
        _cli: Path, directory: Path, environment: dict[str, str], **kwargs: object
    ) -> dict[str, object]:
        assert directory.is_relative_to(workspace)
        Path(environment["TRAVEL_TRACE_FILE"]).write_text(f"TRACE {SENSITIVE}\n", encoding="utf-8")
        progress = kwargs["progress"]
        assert callable(progress)
        progress()
        return {"status": "success", "fixture_evidence": SENSITIVE}

    monkeypatch.setattr(live, "invoke_worker", worker)
    with TemporaryDirectory(dir=tmp_path) as scratch:
        workspace = Path(scratch)
        live.run_live(
            SENSITIVE, context, root, evaluation={"suite": "v3"}, private_workspace=workspace
        )
        assert list(workspace.rglob("report.json"))
    assert not workspace.exists()
    assert not (root / ".cache" / "sessions").exists()
    assert SENSITIVE not in capsys.readouterr().out
