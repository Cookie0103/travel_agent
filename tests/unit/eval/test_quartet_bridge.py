"""Guard the historical adapter without requiring Git history or live provider credentials."""

from pathlib import Path

import pytest

from scripts.live import quartet_bridge as bridge


@pytest.mark.parametrize("arm,folder", [("on", "p343-on"), ("a", "p343-b"), ("b", "../p343-b")])
def test_bridge_rejects_nonhistorical_or_mismatched_location(
    arm: str, folder: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def unexpected(path: Path, version: str) -> None:
        pytest.fail("An invalid destination reached the worktree validator")

    monkeypatch.setattr(bridge, "ROOT", tmp_path)
    monkeypatch.setattr(bridge, "check_tree", unexpected)
    with pytest.raises(ValueError, match="只接受四组"):
        bridge.prepare_history(tmp_path / ".cache" / folder, arm)


@pytest.mark.parametrize("arm,revision", [("a", "55082a1"), ("b", "dedcf84")])
def test_bridge_only_overlays_a_clean_matching_snapshot(
    arm: str, revision: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = tmp_path / ".cache" / ("p343-" + arm)
    old.mkdir(parents=True)

    def wrong_commit(path: Path, version: str) -> None:
        assert path == old and version.startswith(revision)
        raise ValueError("not a clean historical worktree")

    monkeypatch.setattr(bridge, "ROOT", tmp_path)
    monkeypatch.setattr(bridge, "check_tree", wrong_commit)
    with pytest.raises(ValueError, match="not a clean historical worktree"):
        bridge.prepare_history(old, arm)
    assert not list(old.iterdir())
