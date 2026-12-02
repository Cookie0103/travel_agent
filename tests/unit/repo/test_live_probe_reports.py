"""探针从正常入口写本次报告，已归档的历史证据始终保留。"""

import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from backend.adapters.rakuten import Rakuten
from scripts.live import probe_hotel_sort, smoke_langfuse_linkage


@pytest.mark.parametrize(
    ("probe", "archived_name"),
    [
        ("hotel-sort", "t4-rakuten-sort-2026-10-13.json"),
        ("langfuse-linkage", "t6-langfuse-linkage-2026-10-13.json"),
    ],
)
def test_probe_keeps_each_report_and_archived_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    probe: str,
    archived_name: str,
) -> None:
    archived = tmp_path / "archive/phase1/docs/evidence" / archived_name
    archived.parent.mkdir(parents=True)
    archived.write_bytes(b"historical evidence\n")
    if probe == "hotel-sort":
        monkeypatch.setattr(probe_hotel_sort, "ROOT", tmp_path)
        monkeypatch.setattr(
            probe_hotel_sort, "configuration", lambda: {"POSTGRES_PASSWORD": "test"}
        )
        monkeypatch.setenv("RAKUTEN_APP_ID", "test")
        monkeypatch.setenv("RAKUTEN_ACCESS_KEY", "test")
        monkeypatch.setattr(Rakuten, "query", AsyncMock(return_value=([], 0)))
        monkeypatch.setattr(sys, "argv", [probe, "--live"])
        run = probe_hotel_sort.main
    else:
        monkeypatch.setattr(smoke_langfuse_linkage, "ROOT", tmp_path)
        monkeypatch.setattr(smoke_langfuse_linkage, "collect_evidence", lambda: {"status": "test"})
        monkeypatch.setattr(sys, "argv", [probe, "--live", "--trace-cloud"])
        run = smoke_langfuse_linkage.main

    paths: list[Path] = []
    for _ in range(2):
        assert run() == 0
        captured = capsys.readouterr()
        assert archived.read_bytes() == b"historical evidence\n"
        path = Path(captured.err.strip())
        assert path.parent.parent == tmp_path / ".cache/live-probes"
        assert path.parent.name.startswith(probe + "-")
        if os.name == "posix":
            assert path.parent.stat().st_mode & 0o077 == 0
        assert json.loads(path.read_text(encoding="utf-8")) == json.loads(captured.out)
        paths.append(path)
    assert paths[0].parent != paths[1].parent
    assert all(path.is_file() for path in paths)
