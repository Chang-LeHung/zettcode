"""Tests for workspace-scoped JIT harnesses: CRUD, legacy recognition, workspace default, and write locks."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.jit_harness import harness_workspace as hw
from zettcode.jit_harness.harness_paths import harness_root


def _config(tmp_path: Path) -> ZettCodeConfig:
    (tmp_path / "work").mkdir(exist_ok=True)
    return ZettCodeConfig(
        workspace=tmp_path / "work",
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        harness_dir=tmp_path / "harness",
        mcp_enabled=False,
    )


def _add_repo(harness_dir: Path, name: str = "tools") -> Path:
    repo = harness_dir / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "MANIFEST").write_text(
        f'name = "{name}"\nversion = "1.0.0"\ndescription = "desc"\ntools = []\n', encoding="utf-8"
    )
    return repo


def test_create_list_rename_delete_workspace_harness(tmp_path: Path):
    config = _config(tmp_path)

    entry = hw.create_workspace_harness(config, "ci-helper", description="CI tools", created_by="s-1")
    assert entry.name == "ci-helper"
    assert entry.description == "CI tools"
    assert entry.created_by == "s-1"
    assert not entry.legacy_session

    listed = hw.list_workspace_harnesses(config)
    assert [item.name for item in listed] == ["ci-helper"]

    renamed = hw.rename_workspace_harness(config, "ci-helper", "release-helper")
    assert renamed.name == "release-helper"
    assert [item.name for item in hw.list_workspace_harnesses(config)] == ["release-helper"]

    hw.delete_workspace_harness(config, "release-helper")
    assert hw.list_workspace_harnesses(config) == []


def test_legacy_session_directory_is_recognised_as_workspace_harness(tmp_path: Path):
    config = _config(tmp_path)
    legacy_dir = harness_root(config) / "s-deadbeef1234"
    _add_repo(legacy_dir, "old_tools")

    listed = hw.list_workspace_harnesses(config)
    assert len(listed) == 1
    assert listed[0].name == "s-deadbeef1234"
    assert listed[0].repositories == ("old_tools",)
    assert listed[0].legacy_session is True


def test_workspace_default_tracks_rename_and_delete(tmp_path: Path):
    config = _config(tmp_path)
    hw.create_workspace_harness(config, "alpha")
    hw.write_workspace_default(config, "workspace", "alpha")

    resolved = hw.resolve_workspace_default(config)
    assert resolved is not None
    assert resolved[:2] == ("workspace", "alpha")

    hw.rename_workspace_harness(config, "alpha", "beta")
    default = hw.read_workspace_default(config)
    assert default == hw.WorkspaceDefault(scope="workspace", name="beta")

    hw.delete_workspace_harness(config, "beta")
    assert hw.read_workspace_default(config) is None


def test_harness_lock_mutual_exclusion_reentry_and_stale_recovery(tmp_path: Path):
    config = _config(tmp_path)
    entry = hw.create_workspace_harness(config, "shared")

    lock_a = hw.acquire_lock(entry.path, "session-a")
    assert lock_a is not None
    assert hw.holds_lock(entry.path, "session-a")
    assert not hw.holds_lock(entry.path, "session-b")

    # Re-entrant for the same session in the same process.
    assert hw.acquire_lock(entry.path, "session-a") is not None
    # Blocked for another session.
    assert hw.acquire_lock(entry.path, "session-b") is None

    # Protected against rename/delete by another session.
    with pytest.raises(hw.WorkspaceHarnessError, match="write lock"):
        hw.rename_workspace_harness(config, "shared", "renamed", session_id="session-b")
    with pytest.raises(hw.WorkspaceHarnessError, match="write lock"):
        hw.delete_workspace_harness(config, "shared", session_id="session-b")

    # Release lets session-b acquire.
    assert hw.release_lock(entry.path, "session-b") is False
    assert hw.release_lock(entry.path, "session-a") is True
    assert hw.acquire_lock(entry.path, "session-b") is not None
    assert hw.release_lock(entry.path, "session-b") is True

    # Simulate a stale lock from a dead PID (e.g. PID 999999).
    lock_file = hw._lock_path(entry.path)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(
        json.dumps({"pid": 999_999_999, "session_id": "dead-session", "acquired_at": "2020-01-01T00:00:00+00:00"}),
        encoding="utf-8",
    )
    assert hw.inspect_lock(entry.path) is None
    reclaimed = hw.acquire_lock(entry.path, "session-c")
    assert reclaimed is not None
    assert reclaimed.pid == os.getpid()
    assert hw.release_lock(entry.path, "session-c") is True


def test_fork_to_workspace_copies_repositories(tmp_path: Path):
    config = _config(tmp_path)
    src = hw.create_workspace_harness(config, "src")
    _add_repo(src.path, "helper")

    copied = hw.fork_to_workspace(config, src.path, "dst", description="Forked copy", created_by="s-2")
    assert copied.name == "dst"
    assert copied.repositories == ("helper",)
    assert (copied.path / "helper" / "__init__.py").is_file()


def test_default_file_rejects_path_traversal(tmp_path: Path):
    config = _config(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    default_file = harness_root(config) / hw.WORKSPACE_DEFAULT_FILE
    default_file.parent.mkdir(parents=True, exist_ok=True)
    for bad in ("../../outside", str(outside), "../escape", ".hidden", "a/b"):
        default_file.write_text(json.dumps({"scope": "workspace", "name": bad}), encoding="utf-8")
        assert hw.read_workspace_default(config) is None
        assert hw.resolve_workspace_default(config) is None


def test_empty_session_id_is_never_lock_owner_and_rename_migrates_lock(tmp_path: Path):
    config = _config(tmp_path)
    entry = hw.create_workspace_harness(config, "alpha")
    lock = hw.acquire_lock(entry.path, "session-a")
    assert lock is not None
    assert lock.is_owner("") is False
    assert hw.acquire_lock(entry.path, "") is None
    assert hw.holds_lock(entry.path, "") is False

    # Empty session_id cannot rename or delete another session's locked harness.
    with pytest.raises(hw.WorkspaceHarnessError, match="write lock"):
        hw.rename_workspace_harness(config, "alpha", "beta", session_id="")
    with pytest.raises(hw.WorkspaceHarnessError, match="write lock"):
        hw.delete_workspace_harness(config, "alpha", session_id="")

    # Owner renaming migrates the lock file atomically with no leak under the old name.
    renamed = hw.rename_workspace_harness(config, "alpha", "beta", session_id="session-a")
    assert not hw._lock_path(entry.path).exists()
    assert hw.holds_lock(renamed.path, "session-a")
    assert hw.release_lock(renamed.path, "session-a") is True
